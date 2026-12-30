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
| `state()`, `delete()`, `reset()` | Liste, supprime ou vide les variables |
| `save()`, `load()` | Snapshot manuel |
| `await cg(question)` | Recherche dans le code, si CodeGraph est installé |
| `passages(doc, mots)` | Extraits d'un PDF, PPTX, DOCX, EPUB ou texte autour des mots donnés, avec la page |
| `await papers(question, source)` | Recherche d'articles dans PubMed, arXiv ou Crossref ; les résumés restent en variable |

Le `await` fonctionne directement dans une cellule. Une première ligne `%%bash` exécute toute la cellule comme un script shell. `pymupdf`, `pymupdf4llm` et `python-pptx` sont installés pour lire et créer des PDF et des PPTX. `passages()` et `papers()` ne sont pas annoncées à Claude au démarrage : nommez-les pour qu'il s'en serve. `papers()` envoie seulement les mots cherchés au service choisi.

## Fiabilité

- **Rien n'est perdu en silence.** Après un redémarrage, Claude voit ce qui est restauré, ce qui ne l'est pas et quels appels refaire.
- **Interruptions propres.** Un délai dépassé garde les variables et montre la sortie partielle des commandes en cours.
- **Mémoire surveillée.** Avertissement à 1,5 Go, interruption de la cellule à 3 Go.
- **Pas de processus oubliés.** Les commandes et noyaux orphelins sont arrêtés, les états inutilisés depuis 7 jours supprimés.
- **115 tests de bout en bout**, exécutés à travers le vrai protocole MCP.

## Performances

Mesures sur un Mac Apple Silicon avec 8 Go de mémoire :

| Opération | Durée |
|---|---|
| Démarrage du noyau | environ 110 ms |
| Cellule vide | environ 1 ms |
| `await bash("true")` | environ 10 ms |
| 40 commandes en parallèle | environ 200 ms |
| Snapshot de 142 Mo | environ 1 s |

L'économie de tokens dépend de l'usage. Mesurée avec Claude Sonnet sur des tâches à réponse vérifiable (`tests/bench_ab.py`), elle est d'environ 15 à 19 % sur une session de 10 questions enchaînées, et à peu près nulle sur une tâche courte isolée (de -4 % à +13 % de coût). Avec Claude Opus 5.6, la même session de 10 questions a coûté 17 % de plus avec Tamtsit, sans différence de justesse. `tests/bench_tamtsit.py` mesure l'exactitude et l'endurance.

## Installation

### Prérequis

- macOS et [Homebrew](https://brew.sh)
- Claude Code et/ou Claude Desktop
- Facultatif : CodeGraph pour `cg()`, [`deckcraft-cli`](https://github.com/storytold/deckcraft/releases) pour prévisualiser des présentations

`install.sh` installe lui-même Python 3.14 et `uv` s'ils manquent.

### Étapes

1. Quitter Claude.
2. Récupérer le dépôt et lancer l'installation :

   ```bash
   git clone https://github.com/recursive-rainbow/Tamtsit_Harness.git
   cd Tamtsit_Harness && ./install.sh
   ```

3. Rouvrir Claude et vérifier que `tamtsit` apparaît dans `/mcp` (Claude Code) ou dans Réglages > Développeur (Claude Desktop).

Le script demande confirmation avant chaque modification de la configuration de Claude et sauvegarde les fichiers modifiés. Options : `--yes` (sans questions), `--no-tests` (sans la suite de tests, environ 3 min).

## Réglages

Variables d'environnement du serveur :

| Variable | Défaut | Effet |
|---|---|---|
| `REPL_MEMORY_WARN_MB` | `1536` | Seuil d'avertissement mémoire (`0` : jamais) |
| `REPL_MEMORY_LIMIT_MB` | `3072` | Seuil d'interruption (`0` : aucune limite) |
| `REPL_SNAPSHOT_TIMEOUT` | `30` | Durée maximale d'un snapshot, en secondes |
| `REPL_INTERRUPT_GRACE` | `5` | Délai avant de redémarrer un noyau qui ne répond pas |
| `REPL_NO_RESTORE` | non définie | Si définie, ne restaure pas les variables au démarrage |
| `CTX_REPLACE_TRIGGER_BYTES` | `4096` (`12000` avec l'installeur) | Taille maximale d'une sortie complète, moins 300 octets de marge |

Un appel dure 130 secondes par défaut ; Claude peut demander jusqu'à 30 minutes.

## Sécurité

**Ce n'est pas un bac à sable.** `py_run` exécute du code avec vos droits : il peut lire, modifier et supprimer vos fichiers, et accéder au réseau.

- L'installeur propose d'autoriser `py_run` dans Claude Code **sans demande de confirmation**. Refusez cette étape si vous voulez valider chaque appel.
- Les variables et les sorties sont enregistrées dans `~/.claude/state`, lisibles par votre seul compte mais **non chiffrées**. Elles peuvent contenir ce que Claude a lu, secrets compris.
- Un journal local y note aussi les commandes lancées et les fichiers ouverts. Tamtsit n'envoie rien ailleurs, mais ce que `py_run` affiche est transmis à Claude.

## Limites

- Les cellules s'exécutent l'une après l'autre dans une session.
- Les snapshots ignorent les valeurs de plus de 16 Mio et ce qui ne peut pas être sérialisé (connexions, générateurs…).
- À la reprise d'une session, un état de plus de 7 jours n'est plus restauré (12 heures si le client ne donne pas d'identifiant de session).
- La mémoire des commandes lancées avec `bash()` n'est pas surveillée.

## Organisation du dépôt

```text
install.sh                     installation
payload/
├── merge_config.py            ajout à la configuration de Claude
├── CLAUDE-py_run.md           consignes ajoutées à CLAUDE.md
└── claude/
    ├── mcp_tamtsit.py         serveur MCP
    ├── rlm_vendor/
    │   ├── rlm/               noyau (projet tiers)
    │   ├── uhx.py             fonctions et adaptations de Tamtsit
    │   └── LICENSE            licence du noyau
    ├── hooks/                 rappel d'utiliser py_run
    └── tests/                 tests et banc d'essai
```

Lancer les tests après installation :

```bash
cd ~/.claude/tests && ~/.claude/repl-venv/bin/python -m unittest test_tamtsit
```

## Licence

Le noyau `rlm` est un projet tiers sous licence MIT : voir [`payload/claude/rlm_vendor/LICENSE`](payload/claude/rlm_vendor/LICENSE). Le reste du code est sous licence [Apache 2.0](LICENSE).
