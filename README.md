# Chauffage Flex D

Ajuste automatiquement le thermostat Nest autour des événements de pointe Flex D d'Hydro-Québec, et baisse la consigne la nuit.
Le script roule sur GitHub Actions, aux 5 minutes, de décembre à mars.

Le dépôt est public (minutes GitHub Actions gratuites). Les accès Google sont dans les secrets, chiffrés. Ni les journaux d'exécution ni `journal.csv` ne contiennent de données de la maison : seulement les événements (publics), la météo prévue et les actions envoyées.

| Phase | Quand | Ce que fait le script |
|---|---|---|
| Préchauffage | 1,5 à 3 h avant l'événement, selon la température extérieure prévue | ta consigne du moment + 1 °C |
| Pointe | pendant l'événement | mode Eco (la température Eco réglée dans Google Home sert de plancher) |
| Retour | dans l'heure qui suit | sortie d'Eco, retour à la consigne que tu avais avant l'événement |
| Nuit | de 22 h à la remontée | ta consigne du moment − 1 °C (jamais sous 17 °C) |
| Remontée | 2 h 30 avant le lever de 6 h (3 h si on prévoit moins de −15 °C) | retour à la consigne d'avant la nuit, pour une maison réchauffée à 6 h |
| Ailleurs | — | rien : tes réglages manuels sont respectés |

Règles de la nuit :
- **Pas de baisse la nuit qui précède un pic du matin** (pic qui commence avant 10 h) : le préchauffage prend le relais. Si le pic est annoncé après la baisse, la consigne remonte au passage suivant.
- **Tes réglages manuels sont respectés** : si tu changes la consigne pendant la nuit, le script n'y touche plus jusqu'au lendemain. Si le Nest est en Eco ou arrêté au coucher, rien ne se passe.
- Si des passages sont manqués (Pi débranché), la remontée se fait au premier passage, jusqu'à midi.
- Pour arrêter la baisse de nuit : `actif = false` dans la section `[nuit]` de `config.toml`. Heures et baisse se règlent au même endroit.
- Le script ne baisse que le Nest (la chaudière). Pour des chambres plus fraîches, baisser aussi la thermopompe la nuit sur son propre thermostat.

- Événements : [données ouvertes d'Hydro-Québec](https://www.hydroquebec.com/documents-donnees/donnees-ouvertes/evenements-pointe), offre `TPC-DPC`.
- Prévision météo : Open-Meteo (Sainte-Foy).
- Réglages : `config.toml` (consigne, hausse, durées de préchauffage, Eco ou consigne fixe pendant la pointe).
- Chaque action réelle est notée dans `journal.csv` (pas les simulations).
- Le script ne contrôle que le Nest (la chaudière). La thermopompe a son propre thermostat.

## Mise en place (une seule fois)

1. **Google Cloud** ([console.cloud.google.com](https://console.cloud.google.com)) : créer un projet et activer l'API **Smart Device Management**.
2. **Écran de consentement OAuth** : type « Externe », t'ajouter comme utilisateur test, puis **publier l'application (« En production »)**. En mode « Test », le jeton expire après 7 jours. Comme l'appli n'est pas vérifiée, Google affichera un avertissement à l'autorisation : c'est normal, c'est ta propre appli.
3. **Identifiants** : créer un « ID client OAuth », type « Application Web », avec l'URI de redirection autorisée `https://www.google.com`. Noter l'ID client et le secret.
4. **Device Access** ([console.nest.google.com/device-access](https://console.nest.google.com/device-access)) : créer un projet avec cet ID client OAuth. Noter l'identifiant du projet (un UUID).
5. Sur ton ordinateur : `python3 obtenir_jeton.py`, et suivre les instructions. Le script affiche le jeton d'actualisation et vérifie qu'il voit le thermostat.
6. **Secrets GitHub** (Settings → Secrets and variables → Actions → New repository secret) :
   `NEST_PROJET`, `NEST_CLIENT_ID`, `NEST_CLIENT_SECRET`, `NEST_REFRESH_TOKEN`
   (et `NEST_APPAREIL` seulement si tu as plus d'un thermostat).

## Tester

Onglet **Actions** → « Chauffage Flex D » → **Run workflow**, avec « Simulation » coché.
Pour voir ce qui se passerait à une heure précise, indiquer par exemple `2026-12-15T05:00-05:00` dans « Heure à simuler »
(il faut alors qu'un événement soit annoncé ce jour-là).

## Suspendre

Settings → Secrets and variables → Actions → onglet **Variables** → créer `PAUSE` = `1`.
Supprimer la variable (ou mettre `0`) pour reprendre.

Note : dans un dépôt public, GitHub désactive les tâches planifiées après 60 jours sans activité. Si ça arrive, les réactiver dans l'onglet Actions.

## Mode Eco avec heure de fin (app)

Dans l'app, « Passer en mode Eco » demande jusqu'à quand : une heure précise, ou « Activer sans heure de fin ». En mode Eco, toucher le même bouton permet de changer l'heure de fin ou de quitter l'Eco. À l'heure de fin, le script (aux 5 minutes) quitte le mode Eco et le Nest revient à la consigne d'avant.

- Tant que ce mode Eco dure, le script n'y touche pas : pas de baisse de nuit, pas de préchauffage, pas de sortie d'Eco après un pic. Si l'heure de fin tombe pendant un pic, l'Eco reste jusqu'à la fin du pic.
- Si tu quittes l'Eco ailleurs (Google Home, thermostat), le script efface la programmation.
- L'heure de fin est gardée dans la variable de dépôt `ECO_FIN`, visible seulement par toi. Le script la lit par l'API et ne l'écrit jamais dans les journaux, la page publique ou `journal.csv`.

Mise en place (une seule fois) :
1. GitHub → photo de profil → Settings → Developer settings → Personal access tokens → **Fine-grained tokens** → Generate new token.
   Repository access : « Only select repositories » → `chauffage-flexd`. Permissions du dépôt : **Variables : Read and write**. Expiration au choix (ex. 1 an).
2. Dans le dépôt : Settings → Secrets and variables → Actions → New repository secret `JETON_VARIABLES` = ce jeton.
3. Dans l'app (⚙︎) : coller le même jeton dans « Jeton GitHub », enregistrer, puis refaire le code QR pour le cellulaire.

Sans jeton, le mode Eco marche comme avant, sans heure de fin.

## Statut et notifications

- **Page de statut** : https://julienmiron.ca/chauffage-flexd/ (à ajouter à l'écran d'accueil du cellulaire).
  Elle lit `docs/statut.json`, que le script met à jour quand quelque chose change. Aucune donnée de la maison n'y figure.
- **Notifications** : appli [ntfy](https://ntfy.sh) (iOS/Android), abonnement au sujet gardé dans le secret `NTFY_TOPIC`.
  Envoyées quand un pic est annoncé, au début du préchauffage, du pic et du retour, et en cas d'erreur.
- **Chien de garde** : à chaque passage, le workflow fait signe à healthchecks.io (secret `HC_PING_URL`).
  Si plus rien ne roule pendant une heure (Pi débranché, Internet coupé, jeton GitHub expiré), healthchecks.io envoie une alerte sur ntfy.
- **Prochains changements** : la page et l'app listent ce que le script fera dans les 48 prochaines heures (baisse de nuit, remontée, préchauffage, pic, retour). La page publique les écrit par rapport à la consigne habituelle ; l'app privée les écrit en degrés.
- **App privée** : https://julienmiron.ca/chauffage-flexd/app/ — consigne, mode Eco (avec ou sans heure de fin), température intérieure, statut Flex D, prochains changements et historique des notifications.
  Les accès Google sont entrés une fois (transfert par code QR) et restent seulement dans l'appareil ; sans eux, l'app n'affiche rien.
