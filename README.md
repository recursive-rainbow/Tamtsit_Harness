# Tamtsit_Harness
Un REPL Python persistant pour Claude, sous forme de serveur MCP. Un seul outil, py_run, regroupe plusieurs étapes en un appel et garde les données dans des variables plutôt que dans le contexte. Survit aux redémarrages, surveille sa mémoire, pour macOS.

Tamtsit (« essence » en hébreu) donne à Claude Code et Claude Desktop un environnement Python qui reste ouvert entre les appels. Claude y lit des fichiers, lance des commandes shell en parallèle et analyse des données, puis n'affiche que le résultat utile.

- Moins de tokens : les données restent dans des variables, et les longues sorties sont résumées mais récupérables.
- État durable : les variables sont sauvegardées automatiquement, et ce qui n'a pas pu être restauré est signalé.
- Robuste : délais, annulations, processus orphelins et excès de mémoire sont gérés, avec 71 tests de bout en bout.
