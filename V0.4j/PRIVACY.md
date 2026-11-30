# Confidentialité (RGPD)

**Résumé : SC 4DX fonctionne entièrement sur ton ordinateur. Il ne contient ni télémétrie d'usage, ni compte, ni publicité, et n'envoie aucune donnée à qui que ce soit.**

## Données traitées (localement seulement)
| Donnée | Pourquoi | Où | Conservation |
|--------|----------|----|--------------|
| Réglages (`config.json`) | mémoriser tes préférences (ampli, volumes, événements, touches) | `%APPDATA%\SC4DX` | jusqu'à suppression du dossier |
| Journal (`sc_4dx.log`) | diagnostic ; contient des heures, des noms de périphériques audio/iCUE et des événements de jeu ; le nom d'utilisateur Windows est masqué dans les chemins | `%APPDATA%\SC4DX` | jusqu'à suppression |
| Flux du jeu en mémoire (santé, véhicule, siège, solde UEC, etc.) | déduire les événements | mémoire vive uniquement | effacé à la fermeture |
| `telemetry_dump.jsonl` | diagnostic **sur demande** (`"dump": true`, désactivé par défaut) ; contient notamment santé, solde UEC, véhicule | `%APPDATA%\SC4DX` | jusqu'à suppression |
| Saisies clavier/souris/manette | détecter les boutons configurés (tir, etc.) ; seules les touches paramétrées sont utilisées, **rien n'est enregistré** | mémoire vive | non conservé |

## Connexions réseau
- Connexion **locale** au serveur du jeu (`127.0.0.1`, port 2942 ou 50051). Rien ne sort de ta machine.
- Aucune autre connexion. *(Une future vérification de mise à jour interrogera la page GitHub des releases ; elle sera documentée ici et désactivable.)*

## Tes droits
Les données restent sous ton contrôle exclusif : supprime `%APPDATA%\SC4DX` pour tout effacer. L'auteur ne reçoit et ne détient aucune donnée personnelle.

## Si tu partages un journal
Le journal et surtout `telemetry_dump.jsonl` peuvent contenir des informations personnelles : relis-les et retire ce que tu ne veux pas rendre public avant de les joindre à une Issue GitHub (elles sont publiques).
