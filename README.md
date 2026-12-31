# Tamtsit

**Un environnement Python persistant pour Claude, sous forme de serveur MCP.**

Tamtsit (« essence » en hébreu) donne à Claude Code et à Claude Desktop un seul outil, `py_run` : un REPL Python qui reste ouvert d'un appel à l'autre. Claude y lit des fichiers, lance des commandes et analyse des données en une seule étape, puis n'affiche que l'essentiel.

> macOS uniquement · Python 3.14 · Claude Code et Claude Desktop

## Pourquoi

Avec les outils habituels, chaque lecture ou commande est un aller-retour, et tout ce qu'elle renvoie entre dans le contexte de Claude. Avec `py_run`, les étapes sont regroupées et les données restent dans des variables.

```mermaid
flowchart LR
    subgraph A["Outils habituels"]
        direction TB
        A1["Lire le fichier 1"] --> A2["Lire le fichier 2"] --> A3["Lancer grep"] --> A4["Lancer les tests"]
        A4 --> A5["4 allers-retours<br/>toutes les sorties dans le contexte"]
    end
    subgraph B["Avec py_run"]
        direction TB
        B1["1 cellule Python :<br/>lire, chercher, tester, filtrer"] --> B2["1 aller-retour<br/>seul le résumé dans le contexte"]
    end
    A ~~~ B
```

Exemple d'une cellule écrite par Claude :

```python
from pathlib import Path

sources = {p: p.read_text() for p in Path("src").rglob("*.py")}      # reste en mémoire
todo = [p for p, texte in sources.items() if "TODO" in texte]
tests, lint = await asyncio.gather(bash("pytest -q"), bash("ruff check ."))

print(len(sources), "fichiers,", len(todo), "avec TODO")
print(tests.output[-300:], lint.exit_code)
```

À l'appel suivant, `sources` et `tests` sont toujours là.

## Quand Tamtsit est-il efficace ?

Relire le contexte se paie à **chaque aller-retour**. Dans une session de 200 000 tokens, un aller-retour coûte environ 0,04 $ avec Claude Opus 5.6 et 0,02 $ avec Claude Sonnet 5.6. Tamtsit ajoute environ 760 tokens d'instructions à chaque requête : il fait donc économiser de l'argent s'il évite des allers-retours, ou du texte affiché ou écrit.

| Situation | Effet sur le coût |
|---|---|
| **Questions enchaînées sur les mêmes fichiers, avec Sonnet** | **Économie : 7 à 8 % à 200 000 tokens de contexte, 15 à 19 % dans une session courte** |
| Les mêmes questions avec Opus | Surcoût : 2 à 9 % à 200 000 tokens, 17 % dans une session courte |
| Lire une valeur, croiser deux fichiers, à 200 000 tokens | Aucune différence nette : 3 % ou moins en médiane, avec les deux modèles |
| Plusieurs étapes dépendantes réunies en une cellule | Économie probable si un aller-retour est évité ; non mesurée séparément |

En pratique :

- **Utilisez Tamtsit** pour analyser des données en plusieurs temps, garder des résultats en mémoire d'une question à l'autre, ou filtrer de gros fichiers sans les afficher.
- **Bash suffit** pour une commande ou une lecture isolée : Tamtsit n'y apporte rien.
- **Avec Opus, ne l'installez pas pour réduire la facture.** Opus regroupe déjà bien ses commandes avec Bash, et aucun essai n'a montré d'économie nette. L'intérêt est alors de garder les variables, y compris après un redémarrage.

<details>
<summary>Mesures à 200 000 tokens de contexte (30/12/2026)</summary>

Coût médian par essai, effort `medium`, équivalent API :

| Tâche | Sonnet 5.6 sans | Sonnet 5.6 avec | Opus 5.6 sans | Opus 5.6 avec |
|---|---|---|---|---|
| Lire une valeur | 0,044 $ | 0,045 $ | 0,088 $ | 0,088 $ |
| Croiser deux CSV | 0,075 $ | 0,073 $ | 0,154 $ | 0,154 $ |
| 10 questions enchaînées | 0,553 $ | **0,512 $** | **1,020 $** | 1,072 $ |

- 3 essais par case, sauf 2 pour « Lire une valeur » (le premier essai, qui met le contexte en cache, est exclu) et 2 pour les 10 questions avec Opus et Tamtsit (un essai coupé par la limite d'usage du forfait).
- Toutes les réponses des essais complets sont justes, avec et sans Tamtsit.
- Le contexte ajouté est un texte neutre, sans rapport avec les tâches. Avec si peu d'essais, un écart de quelques pour cent reste indicatif.

Pour refaire la mesure : `bench_ab.py --charge 200000 --tasks petit,csv,longue --effort medium --budget 5 --out resultats.json`.

</details>

## Fonctionnement

```mermaid
flowchart TB
    C["Claude Code ou Claude Desktop"] <-->|"MCP (stdio)"| S["Serveur<br/>mcp_tamtsit.py"]
    S <-->|"JSON, une ligne par message"| K["Noyau Python<br/>rlm + uhx.py"]
    K --> SH["Commandes shell<br/>bash()"]
    K --> V[("Variables")]
    V -->|"snapshots automatiques"| D[("~/.claude/state")]
    D -->|"restauration"| V
    S -.->|"délais, mémoire,<br/>redémarrage"| K
```

- **Le serveur** parle à Claude, met les sorties en forme et surveille le noyau.
- **Le noyau** exécute le code dans un processus séparé. S'il plante ou se bloque, le serveur le relance et restaure les variables.
- **Chaque session Claude Code** a son propre noyau : les variables ne se mélangent pas.

### Vie d'un appel

```mermaid
flowchart TB
    P["py_run(code)"] --> E["Exécution dans le noyau"]
    E --> Q{"Terminé à temps<br/>et sous la limite mémoire ?"}
    Q -->|oui| F{"La sortie tient<br/>dans le budget ?"}
    Q -->|non| I["Interruption<br/>variables gardées"]
    I -->|"le noyau ne répond pas"| X["Redémarrage<br/>depuis le dernier snapshot"]
    I --> F
    F -->|oui| T["Sortie complète"]
    F -->|non| U["Aperçu de 5 000 caractères<br/>+ last_output(n) pour le reste"]
```

## Fonctions disponibles dans le REPL

| Fonction | Rôle |
|---|---|
| `await bash(cmd)` | Lance une commande et renvoie `.exit_code`, `.output`, `.duration` |
| `h = bash(cmd)` | Commande en arrière-plan : `h.running`, `h.tail()`, `h.kill()`… |
| `await wait(h)` | Attend une commande longue et renvoie son état et ses dernières lignes |
| `view(chemin, début, n)` | Affiche des lignes numérotées |
| `edit(chemin, ancien, nouveau)` | Remplacement exact, refusé si le texte n'est pas trouvé le nombre de fois prévu |
| `last_output(n)` | Texte complet d'une sortie abrégée (les 10 dernières) |
| `state()`, `delete()`, `reset()` | Liste, supprime ou vide les variables (`reset()` retire aussi les fonctions et les imports) |
| `memory()` | Mémoire du serveur, du noyau et des commandes, pic du noyau et plus grosses variables (tailles estimées) ; ne mesure qu'à l'appel |
| `save()`, `load()` | Snapshot manuel |
| `await cg(question)` | Recherche dans le code, si CodeGraph est installé : le projet ouvert d'abord, puis le texte des fichiers pour un nom que CodeGraph ne montre pas |
| `passages(doc, mots)` | Extraits d'un PDF, PPTX, DOCX, EPUB ou texte autour des mots donnés, avec la page |
| `await papers(question, source)` | Recherche d'articles dans PubMed, arXiv ou Crossref ; les résumés restent en variable |

Le `await` fonctionne directement dans une cellule. Une première ligne `%%bash` exécute toute la cellule comme un script shell. `pymupdf`, `pymupdf4llm` et `python-pptx` sont installés par défaut pour lire et créer des PDF et des PPTX. `passages()` et `papers()` ne sont pas annoncées à Claude au démarrage : nommez-les pour qu'il s'en serve. `papers()` envoie seulement les mots cherchés au service choisi.

## Fiabilité

- **Rien n'est perdu en silence.** Après un redémarrage, Claude voit ce qui est restauré, ce qui ne l'est pas et quels appels refaire. Un snapshot qui n'a pas pu être relu en entier est gardé à part (un seul, le dernier), avec la commande pour le relire.
- **Erreurs explicites.** Si une cellule échoue en route, Claude voit quels noms n'ont pas été définis.
- **Interruptions propres.** Un délai dépassé garde les variables et montre la sortie partielle des commandes en cours.
- **Mémoire surveillée.** Avertissement à 1,5 Go, interruption de la cellule à 3 Go, redémarrage du noyau à 3,5 Go, même entre deux appels. C'est un relevé régulier, pas une limite imposée par le système : un dépassement bref reste possible.
- **Pas de processus oubliés.** Les commandes et noyaux orphelins sont arrêtés, les états inutilisés depuis 7 jours supprimés.
- **144 tests de bout en bout**, exécutés à travers le vrai protocole MCP.

## Performances

Mesures sur un Mac Apple Silicon avec 8 Go de mémoire :

| Opération | Durée |
|---|---|
| Démarrage du noyau | environ 110 ms |
| Cellule vide | environ 1 ms |
| `await bash("true")` | environ 10 ms |
| 40 commandes en parallèle | environ 200 ms |
| Snapshot de 142 Mo | environ 1 s |

Le coût en tokens dépend du modèle et de l'usage : voir [Quand Tamtsit est-il efficace ?](#quand-tamtsit-est-il-efficace-). `tests/bench_ab.py` compare les coûts avec et sans Tamtsit, et `tests/bench_tamtsit.py` mesure l'exactitude et l'endurance.

## Installation

### Prérequis

- macOS et [Homebrew](https://brew.sh)
- Claude Code et/ou Claude Desktop
- Facultatif : `ripgrep` (`rg`, recherche plus rapide que `grep`) et `ruff` (vérification du code Python), proposés par l'installeur ; CodeGraph pour `cg()`, [`deckcraft-cli`](https://github.com/storytold/deckcraft/releases) pour prévisualiser des présentations

`install.sh` installe lui-même Python 3.14 et `uv` s'ils manquent.

### Étapes

1. Quitter Claude.
2. Récupérer le dépôt et lancer l'installation :

   ```bash
   git clone https://github.com/recursive-rainbow/Tamtsit_Harness.git
   cd Tamtsit_Harness && ./install.sh
   ```

3. Rouvrir Claude et vérifier que `tamtsit` apparaît dans `/mcp` (Claude Code) ou dans Réglages > Développeur (Claude Desktop).

Le script demande confirmation avant chaque modification de la configuration de Claude et sauvegarde les fichiers modifiés. Options : `--yes` (sans questions), `--allow-py-run` (autorise `py_run` sans confirmation), `--no-tests` (sans la suite de tests, environ 3 min), `--with` (profils, ci-dessous).

| Profil | Contenu | Disque |
|---|---|---|
| toujours installé | `mcp`, `dill` | 29 Mo |
| `documents` (par défaut) | `pymupdf`, `pymupdf4llm`, `python-pptx` | environ 255 Mo de plus |
| `data` | `numpy`, `duckdb` (SQL sur de gros CSV ou Parquet) | environ 50 Mo de plus que `documents`, qui contient déjà `numpy` |

`./install.sh --with documents,data` installe les deux, `--with none` aucun. Un profil déjà installé n'est jamais retiré. Si un module manque, `py_run` indique comment l'utiliser sans l'installer, avec `uv run --with`. Un profil installé mais non utilisé ne coûte que du disque : rien n'est chargé avant l'`import`.

## Réglages

Variables d'environnement du serveur :

| Variable | Défaut | Effet |
|---|---|---|
| `REPL_MEMORY_WARN_MB` | `1536` | Seuil d'avertissement mémoire (`0` : jamais) |
| `REPL_MEMORY_LIMIT_MB` | `3072` | Seuil d'interruption de la cellule ; le noyau redémarre 1/6 au-dessus (`0` : aucune limite) |
| `REPL_SNAPSHOT_TIMEOUT` | `30` | Durée maximale d'un snapshot, en secondes |
| `REPL_INTERRUPT_GRACE` | `5` | Délai avant de redémarrer un noyau qui ne répond pas |
| `REPL_STATE_LIMIT_MB` | `1024` | Espace disque de tous les états enregistrés (`0` : aucune limite) |
| `REPL_PROTECT` | `1` | `0` : aucun profil protégé (voir [Sécurité](#sécurité)) |
| `REPL_NO_RESTORE` | non définie | Si définie, ne restaure pas les variables au démarrage |
| `CTX_REPLACE_TRIGGER_BYTES` | `4096` (`12000` avec l'installeur) | Taille maximale d'une sortie complète, moins 300 octets de marge |

Un appel dure 130 secondes par défaut ; Claude peut demander jusqu'à 30 minutes.

## Sécurité

**`py_run` exécute du code avec vos droits**, sous un profil protégé de macOS (`sandbox-exec`) actif par défaut :

| Fermé à `py_run` et à ses commandes | Reste ouvert |
|---|---|
| Lecture : clés SSH, GPG et cloud, trousseau, données des navigateurs, historiques du shell | Vos fichiers et projets, en lecture et en écriture |
| Écriture : réglages, hooks et serveur de Claude, fichiers de démarrage du shell, `~/.local/bin` | Le réseau |
| Dans le projet ouvert : `.claude/` (réglages, hooks, commandes…), `.mcp.json`, `.git/hooks` | Les autres commandes |

- **Ce n'est pas une isolation complète** : ce qui reste lisible (projets, fichiers `.env`) peut être envoyé sur le réseau.
- `git push` et `gh` ne marchent plus dans `py_run`, car ils lisent le trousseau : passez par l'outil Bash. `swift build` demande `--disable-sandbox`.
- Pour lever la protection : une ligne par dossier dans `~/.claude/tamtsit-unprotected.txt`, ou `REPL_PROTECT=0` dans la configuration du serveur. Un noyau protégé ne peut faire ni l'un ni l'autre.

- L'installeur demande, dans une question à part, s'il faut autoriser `py_run` dans Claude Code **sans demande de confirmation**. Refusez pour valider chaque appel : le reste s'installe normalement. `--yes` seul ne donne pas cette autorisation.
- Les variables et les sorties sont enregistrées dans `~/.claude/state`, lisibles par votre seul compte mais **non chiffrées**. Une variable qui contient un secret reconnu (nom comme `api_key`, clés `sk-`, `ghp_`, JWT, clé privée…) n'est pas enregistrée : elle est à recréer après un redémarrage. Les clés reconnues sont masquées dans les sorties gardées. Un mot de passe court sous un nom neutre n'est pas reconnu.
- Un journal local y note aussi les commandes lancées et les fichiers ouverts. Tamtsit n'envoie rien ailleurs, mais ce que `py_run` affiche est transmis à Claude.

## Limites

- Les cellules s'exécutent l'une après l'autre dans une session.
- Les snapshots ignorent les valeurs de plus de 16 Mio et ce qui ne peut pas être sérialisé (connexions, générateurs…).
- À la reprise d'une session, un état de plus de 7 jours n'est plus restauré.
- **Claude Desktop ne donne pas d'identifiant de conversation.** Toutes ses conversations partagent les mêmes variables tant que l'app reste ouverte. Après sa fermeture, rien n'est restauré sans demande : `load()` retrouve un `save()` ou indique les derniers états.
- Au-delà de 1 Go, les plus anciennes sessions sont supprimées, sauf celles en cours, de moins d'un jour, très petites ou gardées par `save()`.
- La mémoire des commandes lancées avec `bash()` est signalée au-delà de 1,5 Go, jamais limitée.

## Organisation du dépôt

```text
install.sh                     installation
payload/
├── merge_config.py            ajout à la configuration de Claude
├── requirements-*.txt         dépendances exactes de chaque profil, avec empreintes
├── CLAUDE-py_run.md           consignes ajoutées à CLAUDE.md
└── claude/
    ├── mcp_tamtsit.py         serveur MCP
    ├── rlm_vendor/
    │   ├── rlm/               noyau (projet tiers)
    │   ├── uhx.py             fonctions et adaptations de Tamtsit
    │   ├── uhx_memory.py      mesure de la mémoire, à la demande
    │   ├── uhx_secrets.py     reconnaissance des secrets
    │   ├── uhx_protect.py     profil protégé du noyau
    │   └── LICENSE            licence du noyau
    ├── hooks/                 rappel d'utiliser py_run
    └── tests/                 tests et banc d'essai
```

Lancer les tests après installation :

```bash
cd ~/.claude/tests && ~/.claude/repl-venv/bin/python -m unittest test_tamtsit
```

Ou depuis un clone, sans rien installer dans `~/.claude` (c'est ce que fait la CI) :

```bash
uv venv --python 3.14 .venv && uv pip install --require-hashes --python .venv/bin/python -r payload/requirements-core.txt -r payload/requirements-documents.txt && cd payload/claude/tests && ../../../.venv/bin/python -m unittest test_tamtsit
```

## Licence

Le noyau `rlm` est un projet tiers sous licence MIT : voir [`payload/claude/rlm_vendor/LICENSE`](payload/claude/rlm_vendor/LICENSE). Le reste du code est sous licence [Apache 2.0](LICENSE).
