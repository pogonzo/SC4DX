# SC 4DX — haptique et lumières pour Star Citizen

Outil **libre et non officiel** qui fait vibrer un transducteur basse fréquence (ex. Douk Audio BST-1 via ampli Nobsound NS-10G, USB ou AUX)
et allume des périphériques **Corsair iCUE** en fonction de ce qui se passe dans Star Citizen : allumage et arrêt moteur, post-combustion,
train, quantum, tir, touché, missile, forte G, mort, etc.

> Projet de fan, **sans aucun lien** avec Cloud Imperium Games / Roberts Space Industries ni avec Corsair. « Star Citizen » et « iCUE » appartiennent à leurs propriétaires.
> Licence **GNU GPL v3** — logiciel fourni **sans garantie**. Aucune donnée n'est envoyée sur Internet : voir [PRIVACY.md](PRIVACY.md).

Compatible **Windows 10 et Windows 11 (64 bits)**.

---

## Installation

### Option A — exe prêt à l'emploi (recommandé ; **sans éclairage iCUE**)
1. Télécharge `SC-4DX-vX.Y-win64.zip` dans l'onglet **Releases** du dépôt.
2. Vérifie l'empreinte : `certutil -hashfile SC-4DX-vX.Y-win64.zip SHA256` doit donner la valeur de `SHA256SUMS.txt`.
3. Décompresse où tu veux et lance `SC-4DX.exe` : une icône apparaît près de l'horloge (clic droit → Configurer).

> L'exe publié ne contient pas la bibliothèque iCUE de Corsair (sa licence n'autorise pas expressément de la redistribuer) : vibrations et télémétrie fonctionnent, **pas l'éclairage Corsair**. Pour l'éclairage, utilise l'option B.

> Windows SmartScreen ou ton antivirus peuvent signaler un exe PyInstaller non signé. Vérifie l'empreinte ci-dessus, ou compile toi-même (option B).

### Option B — compiler soi-même (avec l'éclairage iCUE)
1. Installe Python 3.10 à 3.13 (python.org, coche « Add Python to PATH »).
2. Télécharge le dépôt, double-clique `BUILD.bat` (1 à 2 minutes). L'exe est dans `dist\SC-4DX.exe`. `BUILD.bat` installe `cuesdk` sur **ta** machine : l'exe obtenu pilote iCUE, pour **ton usage personnel** (ne le redistribue pas, à cause de la DLL Corsair).
3. Sans compiler : `pip install -r requirements.txt` puis `python sc_haptic.py`.

---

## Premier réglage

1. Lance SC 4DX, ouvre **Configurer** → onglet **Audio**.
2. Choisis le **type de sortie** (USB ou AUX), puis ton ampli dans la liste (⟳ pour rafraîchir). Ampli débranché : l'appli reste silencieuse et le détecte au branchement.
3. Règle le volume, lance Star Citizen, active la télémétrie (ci-dessous). Les réglages s'enregistrent tout seuls.

---

## Activer la télémétrie de Star Citizen (tutoriel)

À partir de **Star Citizen 5.0**, le jeu propose une **télémétrie locale officielle** (SDK publié par CIG : [cig-oss/starcitizen-sdk](https://github.com/cig-oss/starcitizen-sdk)) qui diffuse l'état du personnage et du véhicule.
Elle écoute uniquement sur ta machine (`127.0.0.1`, port 2942), en lecture seule, et **n'est pas activée par défaut**. SC 4DX s'y connecte, lit le schéma dans ton `StarCitizen.exe` et en déduit les événements. Il n'envoie rien au jeu (aucune action déclenchée).

**1. Active le serveur** (au choix, source : [documentation officielle de la télémétrie 5.0.0](https://developers.robertsspaceindustries.com/sc/sdk/5.0.0/telemetry/)) :
- **Dans le jeu (le plus simple)** : *Options → Comms, FOIP, VR & Head Tracking*, mets **Game Telemetry** sur **Yes**. Le service démarre aussitôt sur `127.0.0.1:2942`.
- **Par `user.cfg`** : dans `StarCitizen\LIVE\user.cfg` (à créer s'il n'existe pas), ajoute `server.game.telemetry.enabled = 1`, puis relance le jeu.
- **Par la console du jeu** : `server.game.telemetry.enabled 1` (sans le « = »).

`server.game.telemetry.trigger.actions.enabled` n'est **pas** nécessaire : SC 4DX ne fait que lire et ne déclenche aucune action dans le jeu.

**2. Mot de passe (obligatoire).** Chaque connexion doit présenter le mot de passe de télémétrie du jeu :
- **Automatique (par défaut)** : SC 4DX le lit dans ton profil (`USER\Client\0\Profiles\default\attributes.xml`). Si le jeu n'en a pas encore généré, il le fait au premier lancement avec la télémétrie activée.
- **Manuel** : copie-le depuis le jeu, *Options → Comms, FOIP, VR & Head Tracking → « Game Telemetry Passphrase »*, puis colle-le dans SC 4DX, *Configurer → Touches & Périph. → Mot de passe de télémétrie* (bouton « Détecter » pour vérifier).
- Tu peux aussi définir ton propre mot de passe dans `user.cfg` (128 caractères ASCII imprimables au plus) ; laissé vide, le jeu en génère un.
- Si tu le régénères dans le jeu, SC 4DX relit le nouveau mot de passe à la reconnexion suivante.

Le mot de passe reste sur ton ordinateur (il n'est ni écrit dans le journal ni dans le dump). La connexion locale n'est pas chiffrée (limite du jeu).

**3. Lance le jeu et fais apparaître ton personnage.**

**4. Vérifie** dans `%APPDATA%\SC4DX\sc_4dx.log` : `TELEM statut : live — premier flux reçu`.

**Usage acceptable** (règles de CIG pour cette télémétrie) : l'usage prévu est l'intégration de matériel et d'applications compagnons. Il est interdit de s'en servir pour automatiser le jeu, obtenir un avantage injuste, nuire au jeu ou aux autres joueurs, ou pirater le jeu ; CIG peut retirer les parties de l'API qui sont détournées. SC 4DX ne fait que réagir à ce que le jeu envoie (vibrations, éclairage) et n'envoie aucune commande.

**Si ça ne marche pas**
- `TELEM statut : auth_failed` : mot de passe absent ou refusé → colle celui des Options du jeu (voir ci-dessus).
- `TELEM statut : no_telemetry` : le jeu tourne mais le port est fermé → **Game Telemetry** n'est pas sur **Yes** dans les Options (ou `server.game.telemetry.enabled = 1` absent de `user.cfg`), ou personnage pas encore apparu.
- `TELEM statut : waiting` : le jeu n'est pas lancé.
- Sans télémétrie, SC 4DX retombe sur le `Game.log` et sur les touches (moins d'événements).

> Le schéma peut évoluer à chaque patch du jeu ; SC 4DX le relit dans l'exécutable à chaque démarrage.

**Source des événements** (`%APPDATA%\SC4DX\config.json`) : `"event_source": "telemetry"` (défaut) | `"gamelog"` | `"both"`.
`kill` et `explosion` n'existent que dans le Game.log → `"both"`.

---

## Ce que la télémétrie déclenche (assis dans un véhicule)

| Événement | Déclencheur |
|-----------|-------------|
| Allumage / arrêt moteur | `power.engines` (une impulsion, pas de ronronnement continu) |
| Post-combustion | `boost.engaged` |
| Train / VTOL / transformation | changement d'état |
| Posé au sol | `is_landed` |
| Quantum Drive / sortie | voyants `thr` + `qdrv` |
| Touché | voyant `hit` |
| Verrouillage missile / missile en approche | voyant `misl` |
| Forte G | `g_meter` ≥ 70 % du max, **vaisseaux uniquement** (réarmé sous 50 %) |
| Leurre | stock `countermeasures` qui baisse |
| Mort / vaisseau détruit | santé à 0 / mort en vol |
| **Tir** | bouton de tir, **uniquement** si : mode SCM (pas NAV/QT), armes alimentées, train rentré, poste pilote ou tourelle |

Chaque événement s'active dans l'onglet **Events** ; vibration et couleur iCUE se règlent ensemble dans **Effets**.

---

## Mises à jour

En bas de la fenêtre : bouton **Rechercher une mise à jour** (à la demande) et **Page GitHub**. L'icône de la barre système propose aussi *Page GitHub / mises à jour*.
La vérification **automatique** (1 fois par jour, à l'ouverture) est **désactivée par défaut** : coche *Vérifier automatiquement les mises à jour* pour l'activer.
Dans tous les cas, l'application ne fait qu'une requête vers `api.github.com` (dernière release du dépôt) : aucune donnée personnelle n'est envoyée,
mais GitHub voit, comme pour tout site, ton adresse IP. Rien n'est téléchargé ni installé automatiquement : tu télécharges toi-même la release et tu vérifies son SHA-256.

---

## Fichiers et diagnostic

Tout est local, dans `%APPDATA%\SC4DX` : `config.json`, `sc_4dx.log`, `telemetry_schema.txt`.
Le journal des trames `telemetry_dump.jsonl` est **désactivé par défaut** (il contient santé, solde UEC, noms de sièges…).
Pour un diagnostic : mets `"dump": true` dans la section `telemetry` de `config.json`, joue, puis **relis le fichier avant de le partager**.

## Signaler un bug

Ouvre une *Issue* avec la version, l'heure et quelques lignes de `sc_4dx.log`. Les chemins du journal ne contiennent plus ton nom d'utilisateur Windows, mais relis l'extrait avant de le publier.

## Licence

© PoG DoW — [GNU General Public License v3.0 ou ultérieure](LICENSE). Dépendances : voir [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md).

---

SC 4DX est un projet **indépendant**, non affilié ni approuvé par Roberts Space Industries / Cloud Imperium Games. Il est gratuit et non commercial. Support : [Issues GitHub](https://github.com/pogonzo/SC4DX/issues). Confidentialité : voir [PRIVACY.md](PRIVACY.md).
