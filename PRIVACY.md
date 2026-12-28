# Confidentialité (RGPD)

**Résumé : SC 4DX fonctionne entièrement sur ton ordinateur. Il ne contient ni télémétrie d'usage, ni compte, ni publicité, et n'envoie aucune donnée à qui que ce soit.**

## Données traitées (localement seulement)
| Donnée | Pourquoi | Où | Conservation |
|--------|----------|----|--------------|
| Réglages (`config.json`) | mémoriser tes préférences (ampli, volumes, événements, touches) | `%APPDATA%\SC4DX` | jusqu'à suppression du dossier |
| Journal (`sc_4dx.log`) | diagnostic ; contient des heures, des noms de périphériques audio/iCUE et des événements de jeu ; le nom d'utilisateur Windows est masqué dans les chemins | `%APPDATA%\SC4DX` | jusqu'à suppression |
| Flux du jeu en mémoire (santé, véhicule, siège, solde UEC, etc.) | déduire les événements | mémoire vive uniquement | effacé à la fermeture |
| Mot de passe de télémétrie du jeu | s'authentifier auprès du serveur local du jeu ; lu dans ton profil Star Citizen (`attributes.xml`) ou saisi par toi ; **si tu le saisis**, il est enregistré en clair dans `config.json` ; jamais écrit dans le journal ni le dump | `%APPDATA%\SC4DX` | jusqu'à suppression |
| `telemetry_dump.jsonl` | diagnostic **sur demande** (`"dump": true`, désactivé par défaut) ; contient notamment santé, solde UEC, véhicule | `%APPDATA%\SC4DX` | jusqu'à suppression |
| Saisies clavier/souris/manette | détecter les boutons configurés (tir, etc.) ; seules les touches paramétrées sont utilisées, **rien n'est enregistré** | mémoire vive | non conservé |

## Connexions réseau
- Connexion **locale** au serveur du jeu (`127.0.0.1`, port 2942 ou 50051), non chiffrée (limite du jeu). Rien ne sort de ta machine. La télémétrie du jeu reste sur ton appareil : elle n'est ni vendue, ni utilisée pour de la publicité ou du profilage.
- **Mises à jour (GitHub)** : une seule requête HTTPS, `GET https://api.github.com/repos/pogonzo/SC4DX/releases/latest`, pour connaître la dernière version publiée.
  - Lancée **uniquement** si tu cliques sur « Rechercher une mise à jour », ou chaque jour à l'ouverture si tu as **coché** la vérification automatique (case décochée par défaut).
  - Aucune donnée personnelle envoyée. GitHub reçoit, comme tout serveur web, ton adresse IP et l'identifiant « SC4DX/<version> » ; leur traitement relève de la politique de confidentialité de GitHub.
  - Rien n'est téléchargé ni installé automatiquement.
- Aucune autre connexion.

## Tes droits
Les données restent sous ton contrôle exclusif : supprime `%APPDATA%\SC4DX` pour tout effacer. L'auteur ne reçoit et ne détient aucune donnée personnelle.

## Si tu partages un journal
Le journal et surtout `telemetry_dump.jsonl` peuvent contenir des informations personnelles : relis-les et retire ce que tu ne veux pas rendre public avant de les joindre à une Issue GitHub (elles sont publiques).

## Contact et incidents de sécurité
Support et questions de confidentialité : [Issues GitHub](https://github.com/pogonzo/SC4DX/issues) (n'y publie jamais ton mot de passe de télémétrie). SC 4DX est un projet **indépendant**, non affilié ni approuvé par Roberts Space Industries / Cloud Imperium Games. Tout incident de sécurité touchant la télémétrie sera signalé en privé au support RSI dans les 24 h.
