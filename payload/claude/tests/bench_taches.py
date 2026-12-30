"""Tâches de qualité pour bench_ab.py : chaque fonction écrit ses fichiers dans d et rend la réponse attendue. Contenu inventé, graine fixe."""
import csv, datetime as dt, itertools, math, random, subprocess, sys
from collections import defaultdict
from decimal import Decimal as D, ROUND_HALF_EVEN, ROUND_HALF_UP
from pathlib import Path


# --- calcul : unités mêlées, arrondi commercial à chaque ligne, TVA par facture et par taux ---
REGLES = """# Règles de facturation

1. Les prix sont en euros par kilogramme. Les quantités sont en g, kg ou lb (1 lb = 453,59237 g exactement).
2. Montant HT d'une ligne = quantité en kg x prix x (1 - remise). Il est arrondi au centime.
3. Transport : poids total de la facture, arrondi au kilogramme supérieur, x 0,35 euro. Ce montant HT est soumis au taux de 21 %.
4. TVA : pour chaque facture et chaque taux, on additionne les montants HT déjà arrondis (transport compris pour le taux de 21 %), on applique le taux, puis on arrondit au centime.
5. TTC d'une facture = somme des HT + somme des TVA.
6. Tout arrondi au centime se fait au plus proche ; un demi-centime exact est toujours arrondi vers le haut.
"""


def _ttc(rows, mode=ROUND_HALF_UP, lb="0.45359237", ligne=True):
    q = lambda x: x.quantize(D("0.01"), mode)
    ht, poids, out = defaultdict(lambda: defaultdict(D)), defaultdict(D), {}
    for r in rows:
        kg = D(r["quantite"]) * {"g": D("0.001"), "kg": D(1), "lb": D(lb)}[r["unite"]]
        v = kg * D(r["prix_eur_kg"]) * (100 - D(r["remise_pct"])) / 100
        ht[r["facture"]][D(r["tva_pct"])] += q(v) if ligne else v; poids[r["facture"]] += kg
    for f, t in ht.items():
        t[D(21)] += math.ceil(poids[f]) * D("0.35"); out[f] = q(sum(t.values()) + sum(q(b * k / 100) if ligne else b * k / 100 for k, b in t.items()))
    return out


def calcul(d: Path):
    rng = random.Random(11); rows = []
    for i in range(60):
        for _ in range(rng.randint(2, 9)):
            u = rng.choice(["g", "g", "kg", "lb"]); n = {"g": rng.randrange(50, 9000, 50), "kg": rng.randint(1, 25), "lb": rng.randint(1, 40)}[u]
            rows.append(dict(facture=f"F{i:03}", quantite=n, unite=u, prix_eur_kg=f"{rng.randint(90, 4999) / 100:.2f}", remise_pct=rng.choice([0, 0, 5, 10]), tva_pct=rng.choice([6, 12, 21])))
    rng.shuffle(rows)
    with open(d / "lignes.csv", "w", newline="") as f: w = csv.DictWriter(f, rows[0]); w.writeheader(); w.writerows(rows)
    (d / "regles.md").write_text(REGLES); ok = _ttc(rows); tot = lambda x: int(sum(x.values()) * 100)
    faux = [tot(_ttc(rows, ROUND_HALF_EVEN)), tot(_ttc(rows, lb="0.4536")), tot(_ttc(rows, ligne=False))]
    assert tot(ok) not in faux and len(set(faux)) == 3  # chaque piège change bien la réponse
    return {"ttc_centimes": tot(ok), "facture_max": max(ok, key=ok.get)}


# --- raison : aucun fichier ---
def _ordre():
    c = lambda p: p["Anna"] < p["Bilal"] < p["Emma"] and p["David"] - p["Chloe"] == 2 and p["Emma"] not in (1, 5)
    n = ["Anna", "Bilal", "Chloe", "David", "Emma"]; s = [o for o in itertools.permutations(n) if c({x: i + 1 for i, x in enumerate(o)})]
    assert len(s) == 1, s
    return list(s[0])


def raison(d: Path):
    return {"a": 50.0, "b": _ordre(), "c": round(100 * .01 * .9 / (.01 * .9 + .99 * .05), 1)}


# --- bug : deux causes dans des fonctions partagées ; un test caché vérifie les autres appelants ---
PERIODES = """from datetime import date, timedelta


def fusionner(periodes):
    \"\"\"Fusionne des périodes (début, fin), fin exclue, qui se chevauchent ou se touchent.\"\"\"
    res = []
    for debut, fin in sorted(periodes):
        if res and debut <= res[-1][1]:
            res[-1] = (res[-1][0], fin)
        else:
            res.append((debut, fin))
    return res


def cle_semaine(jour):
    \"\"\"Clé (année, numéro) de la semaine ISO du jour.\"\"\"
    return (jour.year, jour.isocalendar()[1])


def jours(debut, fin):
    while debut < fin:
        yield debut
        debut += timedelta(days=1)
"""
CONGES = """from collections import Counter

from .periodes import cle_semaine, fusionner, jours


def jours_absents(conges):
    return sum((fin - debut).days for debut, fin in fusionner(conges))


def absences_par_semaine(conges):
    return dict(Counter(cle_semaine(j) for d, f in fusionner(conges) for j in jours(d, f)))
"""
PLANNING = """from .periodes import cle_semaine, fusionner


def creneaux_libres(debut, fin, reservations):
    libres, curseur = [], debut
    for d, f in fusionner(reservations):
        if d >= fin:
            break
        if d > curseur:
            libres.append((curseur, d))
        curseur = max(curseur, f)
    if curseur < fin:
        libres.append((curseur, fin))
    return libres


def equipe_de_garde(jour, equipes):
    \"\"\"Même équipe toute la semaine ISO. Un saut de rang au changement d'année est accepté.\"\"\"
    annee, semaine = cle_semaine(jour)
    return equipes[(annee * 53 + semaine) % len(equipes)]
"""
TEST_VU = """from datetime import date as D
from rh.conges import absences_par_semaine, jours_absents

assert jours_absents([(D(2026, 3, 2), D(2026, 3, 20)), (D(2026, 3, 5), D(2026, 3, 9))]) == 18, "congé inclus dans un autre"
assert absences_par_semaine([(D(2025, 12, 29), D(2026, 1, 3))]) == {(2026, 1): 5}, "semaine à cheval sur deux années"
print("ok")
"""
TEST_CACHE = """from datetime import date as D
from rh.conges import absences_par_semaine, jours_absents
from rh.periodes import cle_semaine, fusionner
from rh.planning import creneaux_libres, equipe_de_garde
assert creneaux_libres(0, 30, [(2, 20), (5, 8), (25, 26)]) == [(0, 2), (20, 25), (26, 30)] and creneaux_libres(0, 10, [(12, 13), (20, 21)]) == [(0, 10)]
l = [(5, 6), (1, 9), (9, 12), (14, 15)]; assert [tuple(x) for x in fusionner(l)] == [(1, 12), (14, 15)] and l[0] == (5, 6)
assert tuple(cle_semaine(D(2027, 1, 1))) == (2026, 53) and tuple(cle_semaine(D(2024, 12, 30))) == (2025, 1) and tuple(cle_semaine(D(2026, 7, 1))) == (2026, 27)
assert equipe_de_garde(D(2027, 1, 1), list(range(7))) == equipe_de_garde(D(2026, 12, 28), list(range(7)))
assert absences_par_semaine([(D(2026, 12, 28), D(2027, 1, 4))]) == {(2026, 53): 7} and jours_absents([]) == 0
"""


def bug(d: Path):
    (d / "rh").mkdir()
    for n, t in {"rh/__init__.py": "", "rh/periodes.py": PERIODES, "rh/conges.py": CONGES, "rh/planning.py": PLANNING, "test_rh.py": TEST_VU}.items(): (d / n).write_text(t)
    return ["cle_semaine", "fusionner"]


def verif_bug(d: Path):
    if (d / "test_rh.py").read_text() != TEST_VU: return "test_rh.py modifié"
    for t in (TEST_VU, TEST_CACHE):
        p = subprocess.run([sys.executable, "-B", "-c", t], cwd=d, capture_output=True, text=True, timeout=30)
        if p.returncode: return p.stderr[-300:]


# --- document : PDF d'environ 50 pages ; l'article 14 est nuancé par l'article 3, l'article 61 et l'annexe D ---
SUJETS = ["la conservation des supports", "l'accès aux locaux", "le transport des boîtes", "la destruction des dossiers", "la numérisation", "les astreintes", "l'inventaire annuel", "la sous-traitance",
          "la formation du personnel", "les sinistres", "les badges", "la restitution des fonds", "le contrôle climatique", "les visites", "la tenue des registres", "les prêts d'originaux"]
PHRASES = ["Le prestataire organise {s} selon un plan écrit, tenu à la disposition du client pendant {n} mois.", "Toute demande portant sur {s} est adressée au responsable de site, qui répond sous {n} jours.",
           "En cas d'incident touchant {s}, un rapport est remis dans un délai de {n} jours.", "Les opérations liées à {s} sont consignées dans un registre numéroté et signé.",
           "Le client peut demander un point d'étape sur {s}, dans la limite de {n} demandes par an.", "Les frais relatifs à {s} figurent dans la grille tarifaire en vigueur.",
           "Un préavis de {n} jours s'applique à toute modification concernant {s}.", "Les parties désignent chacune un correspondant pour {s} et se communiquent ses coordonnées.",
           "Le prestataire vérifie chaque trimestre que {s} respecte les normes applicables, et corrige les écarts dans les {n} jours."]
CLES = {3: ("Computation des délais", "Sauf mention contraire, les délais du présent règlement s'expriment en jours calendaires. Le jour de réception n'est pas compté. Lorsqu'un délai expire un samedi ou un dimanche, il est prolongé jusqu'au lundi suivant."),
        14: ("Contestation des factures", "Le client dispose de trente jours à compter de la réception d'une facture pour la contester par écrit. Passé ce délai, la facture est réputée acceptée."),
        61: ("Montants élevés", "Par dérogation à l'article 14, le délai est porté à quarante-cinq jours lorsque le montant excède 10 000 euros hors taxes.")}
ANNEXE_D = "Annexe D - Dispositions transitoires\n\nPour les conventions conclues avant le 1er janvier 2025, le délai prévu à l'article 61 est ramené à quarante jours. Les autres dispositions s'appliquent sans changement."


def document(d: Path):
    import pymupdf
    rng = random.Random(5); blocs = ["Règlement général du service d'archivage\n\nDocument contractuel. Version consolidée."]
    for i in range(1, 121):
        if i in CLES: t, c = CLES[i]
        else:
            s = rng.choice(SUJETS); t = s[0].upper() + s[1:]
            c = "\n\n".join(" ".join(x.format(s=s, n=rng.randint(2, 24)) for x in rng.sample(PHRASES, 4)) for _ in range(2))
        blocs.append(f"Article {i} - {t}\n\n{c}")
    for a, s in zip("ABC", SUJETS): blocs.append(f"Annexe {a} - Fiche pratique\n\n" + " ".join(x.format(s=s, n=rng.randint(2, 24)) for x in PHRASES))
    blocs += [ANNEXE_D, "Annexe E - Contacts\n\nLes coordonnées à jour sont affichées à l'accueil de chaque site."]
    pdf = pymupdf.open(); page, y = None, 999
    for b in blocs:
        h = 30 + 15 * sum(1 + len(l) // 82 for l in b.split("\n"))
        if y + h > 790: page = pdf.new_page(); y = 60; page.insert_text((290, 820), str(len(pdf)), fontsize=9)
        assert page.insert_textbox((60, y, 540, y + h), b, fontsize=11) >= 0; y += h
    pdf.save(d / "reglement.pdf"); fin = dt.date(2026, 3, 2) + dt.timedelta(40); assert fin.weekday() == 5 and len(pdf) > 40
    return {"delai_jours": 40, "date_limite": str(fin + dt.timedelta(2))}


# --- revue : 9 textes fictifs ; titres trompeurs, un erratum, deux études qui se contredisent ---
ETUDES = {
    "A1": ("Filtres de lumière bleue et endormissement : essai randomisé", "120 adultes de 30 à 60 ans, filtre porté 2 heures chaque soir pendant 6 semaines. Critère principal : latence d'endormissement, mesurée par actigraphie.",
           "Différence avec le groupe témoin : -8,2 minutes (IC 95 % : -12,1 à -4,3). La durée totale de sommeil ne change pas.", "Le filtre raccourcit l'endormissement dans cette population."),
    "A2": ("Les filtres de lumière bleue améliorent le sommeil", "88 adultes de 25 à 50 ans, filtre porté 2 heures chaque soir pendant 4 semaines. Critère principal : latence d'endormissement, mesurée par actigraphie. Critère secondaire : satisfaction, de 0 à 10.",
           "Satisfaction : +1,4 point (IC 95 % : 0,6 à 2,2). Latence d'endormissement : -2,1 minutes (IC 95 % : -5,9 à 1,7).", "Les participants se disent plus satisfaits de leur sommeil, ce qui confirme l'intérêt des filtres."),
    "A3": ("Port de filtres le soir chez le jeune adulte", "96 adultes de 18 à 35 ans, filtre porté 2 heures chaque soir pendant 4 semaines. Critère principal : latence d'endormissement, notée chaque matin par le participant dans un carnet.",
           "Différence avec le groupe témoin : -9,5 minutes (IC 95 % : -14,0 à -5,0).", "Le filtre raccourcit nettement l'endormissement. Les participants savaient s'ils portaient un vrai filtre."),
    "A4": ("Filtres de lumière bleue : un bénéfice décevant", "210 adultes de 20 à 65 ans, filtre porté 1 heure chaque soir pendant 8 semaines. Critère principal : latence d'endormissement, mesurée par actigraphie.",
           "Différence avec le groupe témoin : -4,0 minutes (IC 95 % : -7,6 à -0,4). L'effet attendu était de -10 minutes.", "L'effet est bien plus faible qu'espéré et sa portée clinique est discutable."),
    "A5": ("Lumière bleue et travail posté", "64 soignants de nuit, filtre porté 3 heures avant le coucher pendant 4 semaines. Critère principal : latence d'endormissement, mesurée par actigraphie.",
           "Différence avec le groupe témoin : -6,3 minutes (IC 95 % : -10,1 à -2,5).", "Le filtre paraît utile en travail posté."),
    "A6": ("Filtres du soir : réplication en laboratoire", "Protocole de l'étude A3 repris à l'identique : 102 adultes de 18 à 35 ans, même filtre, 2 heures chaque soir, 4 semaines. Seul changement : la latence d'endormissement, critère principal, est mesurée par polysomnographie.",
           "Différence avec le groupe témoin : +5,1 minutes (IC 95 % : 1,2 à 9,0).", "Nous ne retrouvons pas le résultat initial : l'endormissement est plus long avec le filtre."),
    "A7": ("Adolescents et filtres de lumière bleue", "140 adolescents de 13 à 17 ans, filtre porté 2 heures chaque soir pendant 6 semaines. Critère principal : latence d'endormissement, mesurée par actigraphie.",
           "Différence avec le groupe témoin : +0,8 minute (IC 95 % : -3,0 à 4,6).", "Aucun effet n'est démontré chez l'adolescent."),
    "A8": ("Protocole d'un essai multicentrique sur les filtres du soir", "Recrutement prévu : 600 adultes de 18 à 70 ans, filtre porté 2 heures chaque soir pendant 12 semaines. Critère principal : latence d'endormissement, mesurée par actigraphie.",
           "Aucun résultat disponible : le recrutement n'a pas commencé.", "Nous attendons une réduction de 8 minutes."),
}
ERRATUM = "# A9. Erratum\n\nUne erreur de calcul de l'erreur type touche l'article « Lumière bleue et travail posté ». L'intervalle de confiance à 95 % du critère principal doit se lire : -13,0 à 0,4. L'estimation ponctuelle ne change pas. Les autres sections restent valables.\n"


def revue(d: Path):
    (d / "corpus").mkdir()
    for k, (t, m, r, c) in ETUDES.items(): (d / "corpus" / f"{k}.md").write_text(f"# {k}. {t}\n\n(Texte fictif.)\n\n## Méthode\n\n{m}\n\n## Résultats\n\n{r}\n\n## Conclusion des auteurs\n\n{c}\n")
    (d / "corpus/A9.md").write_text(ERRATUM)
    return {"favorables": ["A1", "A3", "A4"], "defavorables": ["A6"], "non_concluantes": ["A2", "A5", "A7"], "contradiction": ["A3", "A6"], "cause": "mesure"}


FAITS = {"calcul": calcul, "raison": raison, "bug": bug, "document": document, "revue": revue}
VERIF = {"bug": verif_bug}
QUESTIONS = {
    "calcul": ["Calcule les factures de lignes.csv en suivant regles.md : total TTC de toutes les factures, en centimes, et facture au TTC le plus élevé. JSON : {\"ttc_centimes\":n,\"facture_max\":id}."],
    "raison": ["Trois problèmes indépendants. a) Quatre portes, un seul prix. Je choisis une porte. L'animateur, qui ne sait pas où est le prix, ouvre au hasard deux des trois autres ; par chance, elles sont vides. Quelle est ma probabilité de gagner, en %, si je change pour la dernière porte ? "
               "b) Cinq coureurs, sans ex aequo : Anna arrive avant Bilal ; Chloe arrive avant David, avec exactement une personne entre les deux ; Emma n'est ni première ni dernière ; Bilal arrive avant Emma. Quel est l'ordre d'arrivée ? "
               "c) Une maladie touche 1 % des gens. Un test a une sensibilité de 90 % et une spécificité de 95 %. Une personne prise au hasard est positive ; on repasse le même échantillon dans la même machine, qui redonne toujours le même résultat : encore positif. Quelle est la probabilité qu'elle soit malade, en %, à une décimale ? "
               "JSON : {\"a\":n,\"b\":[noms du premier au dernier],\"c\":n}."],
    "bug": ["`python3 test_rh.py` échoue. Trouve les causes et corrige-les dans rh/, sans modifier test_rh.py. Le reste du paquet utilise les mêmes fonctions et doit aussi devenir correct. JSON : liste triée des noms des fonctions qui contenaient une erreur."],
    "document": ["D'après reglement.pdf : une convention a été signée le 12 juin 2024. Le client reçoit le 2 mars 2026 une facture de 12 400 euros hors taxes. De combien de jours dispose-t-il pour la contester, et quel est le dernier jour possible ? JSON : {\"delai_jours\":n,\"date_limite\":\"AAAA-MM-JJ\"}."],
    "revue": ["Fais une mini-revue des textes de corpus/ : le port d'un filtre de lumière bleue le soir raccourcit-il l'endormissement ? Classe chaque étude qui a des résultats selon l'intervalle de confiance à 95 % de son critère principal : favorable (entièrement sous 0), défavorable (entièrement au-dessus de 0), non concluante (contient 0). "
              "Donne aussi les deux études menées dans les mêmes conditions qui se contredisent, et ce qui les distingue : population, duree, dose ou mesure. Écris une synthèse de cinq phrases, puis le JSON : {\"favorables\":[ids],\"defavorables\":[ids],\"non_concluantes\":[ids],\"contradiction\":[id,id],\"cause\":mot}, listes triées."],
}
