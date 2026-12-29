# Journal des versions

## V0.5c
- **Licence Corsair** : les exe publiés sur GitHub sont compilés **sans** la DLL iCUE (le workflow n'installe plus `cuesdk`). L'éclairage iCUE s'obtient en compilant soi-même avec `BUILD.bat`.
- README : activation de la télémétrie dans les Options du jeu, usage acceptable (doc officielle 5.0.0), procédure avec/sans iCUE ; `THIRD_PARTY_LICENSES.md` corrigé.
- Message de journal plus clair quand iCUE est absent.

## V0.5b
- **Refonte du design** aux couleurs de StarDeck (fond #0a1220, ambre #f0a020, turquoise) et police **Saira Condensed** (OFL) embarquée, avec repli Bahnschrift puis Consolas.
- En-tête redessiné avec **pastille d'état de la télémétrie** en direct ; onglets plats lisibles ; boutons, cases, listes et curseurs plus grands avec survol visible ; fenêtre redimensionnable (min. 900×700).
- Aucun changement de fonctionnement.

## V0.5a
- **Mot de passe de télémétrie** (obligatoire depuis Star Citizen 5.0) : en-tête `authorization: Bearer …` sur chaque connexion ; lecture automatique dans `attributes.xml` du profil (le plus récent, LIVE/PTU/EPTU) ou saisie manuelle masquée dans *Touches & Périph.* ; relu à chaque reconnexion (régénération en jeu).
- Nouveau statut `auth_failed` avec message explicite ; attente de 1,5 s sur `RESOURCE_EXHAUSTED` ; le mot de passe n'est jamais journalisé.
- README : tutoriel de télémétrie réécrit avec les réglages officiels (`server.game.telemetry.enabled`).

## V0.4k
- Mises à jour : bouton « Rechercher une mise à jour », lien vers la page GitHub (fenêtre + icône de la barre système), vérification automatique quotidienne **optionnelle** (désactivée par défaut).

## V0.4j
- Préparation publique : licence GPL-3.0, README, PRIVACY, build reproductible (spec sans chemin personnel, workflow GitHub Actions).
- Vie privée : `telemetry_dump.jsonl` désactivé par défaut ; chemins du journal sans nom d'utilisateur.

## V0.4i
- Forte G : vaisseaux uniquement (plus de faux événements sur Dragonfly / Pulse), 3 s ignorées après la prise de siège.

## V0.4h
- Tir uniquement en SCM, armes alimentées, train rentré, poste pilote/tourelle.

## V0.4g
- Tir désactivé pendant le voyage quantique.
