# SC 4DX — haptique et lumières pour Star Citizen

Outil **libre et non officiel** qui fait vibrer un transducteur basse fréquence (ex. Douk Audio BST-1 via ampli Nobsound NS-10G, USB ou AUX)
et allume des périphériques **Corsair iCUE** en fonction de ce qui se passe dans Star Citizen : allumage et arrêt moteur, post-combustion,
train, quantum, tir, touché, missile, forte G, mort, etc.

> Projet de fan, **sans aucun lien** avec Cloud Imperium Games / Roberts Space Industries ni avec Corsair. « Star Citizen » et « iCUE » appartiennent à leurs propriétaires.
> Licence **GNU GPL v3** — logiciel fourni **sans garantie**. Aucune donnée n'est envoyée sur Internet : voir [PRIVACY.md](PRIVACY.md).

Compatible **Windows 10 et Windows 11 (64 bits)**.

---

## Installation

### Option A — exe prêt à l'emploi (recommandé)
1. Télécharge `SC-4DX-vX.Y-win64.zip` dans l'onglet **Releases** du dépôt.
2. Vérifie l'empreinte : `certutil -hashfile SC-4DX-vX.Y-win64.zip SHA256` doit donner la valeur de `SHA256SUMS.txt`.
3. Décompresse où tu veux et lance `SC-4DX.exe` : une icône apparaît près de l'horloge (clic droit → Configurer).

> Windows SmartScreen ou ton antivirus peuvent signaler un exe PyInstaller non signé. Vérifie l'empreinte ci-dessus, ou compile toi-même (option B).

### Option B — compiler soi-même
1. Installe Python 3.10 à 3.13 (python.org, coche « Add Python to PATH »).
2. Télécharge le dépôt, double-clique `BUILD.bat` (1 à 2 minutes). L'exe est dans `dist\SC-4DX.exe`.
3. Sans compiler : `pip install -r requirements.txt` puis `python sc_haptic.py`.

---

## Premier réglage

1. Lance SC 4DX, ouvre **Configurer** → onglet **Audio**.
2. Choisis le **type de sortie** (USB ou AUX), puis ton ampli dans la liste (⟳ pour rafraîchir). Ampli débranché : l'appli reste silencieuse et le détecte au branchement.
3. Règle le volume, lance Star Citizen, active la télémétrie (ci-dessous). Les réglages s'enregistrent tout seuls.

---

## Activer la télémétrie de Star Citizen (tutoriel)

Les versions récentes du jeu (LIVE 4.10.2+ / PTU 5.0) embarquent un serveur local **non documenté** par l'éditeur qui diffuse l'état du personnage et du véhicule.
Il écoute uniquement sur ta machine (`127.0.0.1`, port 2942) et est en lecture seule. SC 4DX s'y connecte, lit le schéma des données dans ton `StarCitizen.exe` et en déduit les événements.
Il n'est pas activé par défaut.

**1. Active le serveur (choisis selon ton canal)**

| Canal | Action |
|-------|--------|
| **LIVE 4.10.x** | Ouvre PowerShell et tape `setx GRPC_CLIENT_SERVER_ENABLED true`. Ferme **complètement** le RSI Launcher (y compris l'icône près de l'horloge) puis relance-le. |
| **PTU 5.0** | Dans `StarCitizen\PTU\user.cfg`, ajoute `server.game.telemetry.enabled=1` (et, si rien ne répond, `grpc.client.server.enabled=1`). |

**2. Lance le jeu et fais apparaître ton personnage.** Le flux démarre quand le personnage est en jeu (pas sur l'écran de menu).

**3. Vérifie**
- Dans PowerShell : `Test-NetConnection 127.0.0.1 -Port 2942` → `TcpTestSucceeded : True`.
- Dans `%APPDATA%\SC4DX\sc_4dx.log`, cherche `TELEM statut : live — premier flux reçu`.

**Si ça ne marche pas**
- `TELEM statut : no_telemetry` : le jeu tourne mais le port est fermé → variable ou `user.cfg` non pris en compte (relancer le Launcher complètement).
- `TELEM statut : waiting` : le jeu n'est pas lancé.
- Sans télémétrie, SC 4DX retombe sur le `Game.log` et sur les touches (moins d'événements).

> Ces réglages sont des fonctions internes et non documentées du jeu : ils peuvent changer ou disparaître à chaque patch.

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
