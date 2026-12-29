# Dépendances et licences

SC 4DX est sous GNU GPL v3 ou ultérieure. Il utilise les bibliothèques suivantes, installées par `pip` (licences indiquées à titre d'information — vérifie les pages officielles de chaque projet pour la version que tu utilises) :

| Paquet | Licence |
|--------|---------|
| sounddevice | MIT |
| numpy | BSD-3-Clause |
| pynput | LGPL-3.0 |
| pystray | LGPL-3.0 |
| pillow | MIT-CMU (HPND) |
| grpcio | Apache-2.0 |
| protobuf | BSD-3-Clause |
| cuesdk (iCUE SDK, optionnel) | le wrapper Python est sous licence MIT ; la DLL Corsair qu'il contient reste soumise à la licence de Corsair, qui n'autorise pas expressément la redistribution. **Les exe publiés dans les Releases sont donc compilés sans iCUE** ; si tu compiles toi-même avec `BUILD.bat`, `pip` installe la DLL sur ta machine pour ton usage personnel et tu ne dois pas redistribuer l'exe obtenu |
| PyInstaller (compilation) | GPL-2.0 avec exception pour les programmes produits |

Tkinter fait partie de la distribution Python (licence PSF).
Le fichier `StarCitizen.exe` n'est ni fourni ni copié : SC 4DX lit sur ta machine le schéma de données qu'il contient.

## Saira Condensed (police de l'interface)
- Copyright 2016 The Saira Project Authors. Licence **SIL Open Font License 1.1** (texte : `fonts/OFL.txt`). Source : https://github.com/google/fonts/tree/main/ofl/sairacondensed
- Les fichiers de police sont embarqués tels quels, sans modification.
