#!/usr/bin/env python3
"""Ajuste le thermostat Nest autour des événements de pointe Flex D d'Hydro-Québec.

Le script est sans état : à chaque passage, il regarde l'heure, les événements
annoncés et l'état du Nest, puis décide quoi faire.

- Préchauffage : quelques heures avant un événement, consigne normale + hausse.
- Pointe : mode Eco (ou consigne réduite) pendant l'événement.
- Retour : dans l'heure qui suit, sortie d'Eco et consigne normale.
- Nuit : à l'heure du coucher, consigne baissée ; remontée assez tôt pour que la maison
  soit réchauffée à l'heure du lever. Pas de baisse la nuit qui précède un pic du matin.
- Le reste du temps, le script ne touche à rien (tes réglages manuels sont respectés).

Variables d'environnement :
  NEST_PROJET, NEST_CLIENT_ID, NEST_CLIENT_SECRET, NEST_REFRESH_TOKEN  (obligatoires)
  NEST_APPAREIL   identifiant du thermostat (facultatif : sinon le premier trouvé)
  SIMULATION=1    affiche les décisions sans rien envoyer au Nest
  PAUSE=1         ne fait rien (variable de dépôt, pour suspendre l'automatisation)
  MAINTENANT      heure à simuler, ISO 8601 (tests seulement)
  EVENEMENT_TEST  événement fictif « début/fin » en ISO 8601 (tests seulement)
  NTFY_TOPIC      sujet ntfy.sh pour les notifications (facultatif)
"""
from __future__ import annotations

import csv
import json
import os
import sys
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from datetime import time as heure_du_jour
from pathlib import Path
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/Toronto")
ICI = Path(__file__).resolve().parent
URL_HQ = "https://donnees.solutions.hydroquebec.com/donnees-ouvertes/data/json/pointeshivernales.json"
URL_METEO = "https://api.open-meteo.com/v1/forecast"
URL_SDM = "https://smartdevicemanagement.googleapis.com/v1"
URL_JETON = "https://oauth2.googleapis.com/token"
JOURNAL = ICI / "journal.csv"


# --------------------------------------------------------------------------- outils

def requete(url: str, donnees: bytes | None = None, entetes: dict | None = None,
            methode: str | None = None, essais: int = 3) -> dict:
    """Requête HTTP ; réessaie (après 5 s puis 15 s) quand le serveur a une panne passagère."""
    for n in range(essais):
        req = urllib.request.Request(url, data=donnees, headers=entetes or {}, method=methode)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                corps = r.read()
            return json.loads(corps) if corps else {}
        except urllib.error.HTTPError as e:
            message = f"{e.code} sur {url.split('?')[0]} : {e.read().decode(errors='replace')}"
            if e.code < 500 and e.code != 429:
                raise RuntimeError(message) from e
        except (urllib.error.URLError, TimeoutError) as e:
            message = f"{url.split('?')[0]} injoignable : {e}"
        if n < essais - 1:
            time.sleep(5 if n == 0 else 15)
    raise RuntimeError(message)


def lire_config() -> dict:
    with open(ICI / "config.toml", "rb") as f:
        return tomllib.load(f)


# --------------------------------------------------------------------------- sources

def evenements(offre: str) -> list[tuple[datetime, datetime]]:
    """Événements de pointe annoncés pour l'offre (ex. TPC-DPC)."""
    donnees = requete(URL_HQ)
    res = {
        (datetime.fromisoformat(e["dateDebut"]), datetime.fromisoformat(e["dateFin"]))
        for e in donnees.get("evenements", [])
        if offre in e.get("offre", "")
    }
    return sorted(res)


_PREVISION: dict = {}  # une seule requête Open-Meteo par passage


def temperature_prevue(moment: datetime, cfg: dict) -> float | None:
    """Température extérieure prévue à l'heure du moment (Open-Meteo)."""
    params = urllib.parse.urlencode({
        "latitude": cfg["meteo"]["latitude"],
        "longitude": cfg["meteo"]["longitude"],
        "hourly": "temperature_2m",
        "timezone": "America/Toronto",
        "forecast_days": 3,
    })
    try:
        if "donnees" not in _PREVISION:
            _PREVISION["donnees"] = None
            _PREVISION["donnees"] = requete(f"{URL_METEO}?{params}")
        d = _PREVISION["donnees"]
        if d is None:
            return None
        cle = moment.astimezone(TZ).strftime("%Y-%m-%dT%H:00")
        return d["hourly"]["temperature_2m"][d["hourly"]["time"].index(cle)]
    except Exception as e:  # la météo n'est qu'un raffinement
        print(f"Prévision météo indisponible : {e}")
        return None


# --------------------------------------------------------------------------- Nest

class Nest:
    def __init__(self, projet: str, client_id: str, secret: str, refresh: str,
                 appareil: str | None = None):
        jeton = requete(URL_JETON, methode="POST", donnees=urllib.parse.urlencode({
            "client_id": client_id,
            "client_secret": secret,
            "refresh_token": refresh,
            "grant_type": "refresh_token",
        }).encode())["access_token"]
        self.entetes = {"Authorization": f"Bearer {jeton}", "Content-Type": "application/json"}
        if not appareil:
            appareils = requete(f"{URL_SDM}/enterprises/{projet}/devices", entetes=self.entetes)
            thermostats = [a for a in appareils.get("devices", []) if a["type"].endswith("THERMOSTAT")]
            if not thermostats:
                raise RuntimeError("Aucun thermostat trouvé dans le projet Device Access.")
            appareil = thermostats[0]["name"]
        elif "/" not in appareil:
            appareil = f"enterprises/{projet}/devices/{appareil}"
        self.nom = appareil

    def etat(self) -> dict:
        t = requete(f"{URL_SDM}/{self.nom}", entetes=self.entetes)["traits"]
        return {
            "mode": t["sdm.devices.traits.ThermostatMode"]["mode"],
            "eco": t["sdm.devices.traits.ThermostatEco"]["mode"] == "MANUAL_ECO",
            "consigne": t.get("sdm.devices.traits.ThermostatTemperatureSetpoint", {}).get("heatCelsius"),
            "interieur": t["sdm.devices.traits.Temperature"]["ambientTemperatureCelsius"],
        }

    def _commande(self, commande: str, params: dict) -> None:
        requete(f"{URL_SDM}/{self.nom}:executeCommand", methode="POST", entetes=self.entetes,
                donnees=json.dumps({"command": commande, "params": params}).encode())

    def eco(self, actif: bool) -> None:
        self._commande("sdm.devices.commands.ThermostatEco.SetMode",
                       {"mode": "MANUAL_ECO" if actif else "OFF"})

    def consigne(self, celsius: float) -> None:
        self._commande("sdm.devices.commands.ThermostatTemperatureSetpoint.SetHeat",
                       {"heatCelsius": round(celsius, 1)})


# --------------------------------------------------------------------------- décision

@dataclass
class Phase:
    nom: str                      # "prechauffage", "pointe" ou "retour"
    debut: datetime
    fin: datetime
    temp_ext: float | None = None
    heures_prechauffage: float | None = None


def heures_prechauffage(temp: float | None, cfg: dict) -> float:
    p = cfg["prechauffage"]
    if temp is None:
        return p["heures_par_defaut"]
    if temp < -15:
        return p["heures_tres_froid"]
    if temp < -5:
        return p["heures_froid"]
    return p["heures_doux"]


def phase_actuelle(maintenant: datetime, evts, cfg: dict, temp_fn=temperature_prevue) -> Phase | None:
    for debut, fin in evts:
        if debut <= maintenant < fin:
            return Phase("pointe", debut, fin, temp_fn(maintenant, cfg))
    p = cfg["prechauffage"]
    max_h = max(p["heures_doux"], p["heures_froid"], p["heures_tres_froid"], p["heures_par_defaut"])
    for debut, fin in evts:
        if maintenant < debut <= maintenant + timedelta(hours=max_h):
            t = temp_fn(debut, cfg)
            h = heures_prechauffage(t, cfg)
            if maintenant >= debut - timedelta(hours=h):
                return Phase("prechauffage", debut, fin, t, h)
    for debut, fin in evts:
        if fin <= maintenant < fin + timedelta(minutes=cfg["retour"]["minutes"]):
            return Phase("retour", debut, fin)
    return None


def actions_voulues(phase: Phase, etat: dict, cfg: dict, base: float | None = None) -> list[tuple[str, object]]:
    """Liste des commandes à envoyer, ex. [("eco", True), ("consigne", 21.0)].
    base : consigne que tu avais avant l'événement (sinon consigne_normale de config.toml)."""
    normale = cfg["consigne_normale"] if base is None else base
    acts: list[tuple[str, object]] = []

    if phase.nom == "prechauffage":
        cible = normale + cfg["prechauffage"]["hausse"]
        if etat["eco"]:
            acts.append(("eco", False))
        if etat["eco"] or etat["consigne"] is None or etat["consigne"] < cible - 0.05:
            acts.append(("consigne", cible))

    elif phase.nom == "pointe":
        pc = cfg["pointe"]
        pendant = pc["pendant"]
        seuil = pc.get("seuil_grand_froid")
        if seuil is not None and phase.temp_ext is not None and phase.temp_ext < seuil:
            pendant = pc["consigne_grand_froid"]
        if pendant == "eco":
            if not etat["eco"]:
                acts.append(("eco", True))
        else:
            if etat["eco"]:
                acts.append(("eco", False))
            if etat["eco"] or etat["consigne"] is None or abs(etat["consigne"] - float(pendant)) > 0.05:
                acts.append(("consigne", float(pendant)))

    elif phase.nom == "retour":
        # On ne remet la consigne que si elle vient de nous (Eco ou préchauffage),
        # pour ne pas écraser un réglage manuel fait après l'événement.
        consigne_pointe = cfg["pointe"]["pendant"]
        if etat["eco"]:
            acts += [("eco", False), ("consigne", normale)]
        elif etat["consigne"] is not None and (
            etat["consigne"] > normale + 0.05
            or (consigne_pointe != "eco" and abs(etat["consigne"] - float(consigne_pointe)) <= 0.05)
            or abs(etat["consigne"] - cfg["pointe"].get("consigne_grand_froid", -99)) <= 0.05
        ):
            acts.append(("consigne", normale))
    return acts


# --------------------------------------------------------------------------- mode Eco programmé (app)

# L'app privée garde l'heure de fin du mode Eco dans la variable de dépôt ECO_FIN
# (Settings → Secrets and variables → Actions → Variables). Les variables ne sont visibles que
# par les collaborateurs ; le script la lit par l'API avec le secret JETON_VARIABLES et ne l'écrit
# jamais dans les journaux (publics). Valeurs : heure ISO 8601, ou « aucune » (pas d'heure de fin).
VARIABLE_ECO = "ECO_FIN"


@dataclass
class ProgEco:
    fin: datetime | None      # None : pas d'heure de fin
    modifiee: datetime        # dernière modification de la variable


def _api_variables(methode: str = "GET") -> dict | None:
    jeton = os.environ.get("JETON_VARIABLES", "").strip()
    if not jeton:
        return None
    depot = os.environ.get("GITHUB_REPOSITORY", "JulienMiron/chauffage-flexd")
    req = urllib.request.Request(
        f"https://api.github.com/repos/{depot}/actions/variables/{VARIABLE_ECO}", method=methode,
        headers={"Authorization": f"Bearer {jeton}", "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            corps = r.read()
        return json.loads(corps) if corps else {}
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise RuntimeError(f"Variable {VARIABLE_ECO} : erreur {e.code}") from e


def lire_prog_eco() -> ProgEco | None:
    """Programmation Eco faite dans l'app, ou None. Une panne de GitHub n'arrête pas le script."""
    try:
        v = _api_variables()
    except Exception as e:
        print(f"Programmation Eco illisible ({str(e)[:80]}) : ignorée pour ce passage.")
        return None
    if not v or not v.get("value"):
        return None
    modifiee = datetime.fromisoformat(v.get("updated_at") or v.get("created_at") or "1970-01-01T00:00:00Z")
    valeur = v["value"].strip()
    if valeur == "aucune":
        return ProgEco(None, modifiee)
    try:
        return ProgEco(datetime.fromisoformat(valeur), modifiee)
    except ValueError:
        print("Programmation Eco illisible : ignorée.")
        return None


def effacer_prog_eco() -> None:
    try:
        _api_variables("DELETE")
    except Exception as e:
        print(f"Programmation Eco non effacée ({str(e)[:80]}) : on réessaiera.")


# --------------------------------------------------------------------------- nuit

PLANCHER = 17.0  # jamais de consigne de nuit plus basse


def _heure(texte: str) -> heure_du_jour:
    hh, mm = texte.split(":")
    return heure_du_jour(int(hh), int(mm))


@dataclass
class Nuit:
    cle: str             # date du soir, ex. « 2026-12-15 »
    debut: datetime      # baisse de la consigne
    remontee: datetime   # retour à la consigne habituelle
    lever: datetime      # heure où la maison doit être revenue à la consigne habituelle
    sautee: bool         # pas de baisse : un pic commence avant la fin de la matinée


def nuit_active(cfg: dict) -> bool:
    return bool(cfg.get("nuit", {}).get("actif"))


def heures_remontee(temp: float | None, cfg: dict) -> float:
    n = cfg["nuit"]
    if temp is not None and temp < -15:
        return n["heures_remontee_tres_froid"]
    return n["heures_remontee"]


def nuit_du_soir(soir: date, evts, cfg: dict, temp_fn=temperature_prevue) -> Nuit:
    n = cfg["nuit"]
    debut = datetime.combine(soir, _heure(n["debut"]), TZ)
    lever = datetime.combine(soir + timedelta(days=1), _heure(n["lever"]), TZ)
    t = temp_fn(lever, cfg)
    t = None if t is None else round(t)  # arrondi : l'heure de remontée ne bouge pas à chaque prévision
    remontee = lever - timedelta(hours=heures_remontee(t, cfg))
    # Un pic qui commence entre le coucher et la fin de la matinée : pas de baisse cette nuit-là
    # (le préchauffage prend le relais).
    sautee = any(debut <= d < lever + timedelta(hours=4) for d, _ in evts)
    return Nuit(soir.isoformat(), debut, remontee, lever, sautee)


def nuit_en_cours(maintenant: datetime, evts, cfg: dict, temp_fn=temperature_prevue) -> Nuit | None:
    """La nuit dont on est entre le coucher et midi le lendemain (rattrapage), sinon None."""
    if not nuit_active(cfg):
        return None
    m = maintenant.astimezone(TZ)
    soir = m.date() if m.time() >= _heure(cfg["nuit"]["debut"]) else m.date() - timedelta(days=1)
    n = nuit_du_soir(soir, evts, cfg, temp_fn)
    if n.debut <= m < n.lever + timedelta(hours=6):
        return n
    return None


def actions_nuit(n: Nuit, maintenant: datetime, etat: dict, memo: dict, cfg: dict) -> tuple[list, dict]:
    """Commandes de la nuit et mémoire de nuit mise à jour.
    mémoire : {"cle", "baissee", "remontee", "consigne_base", "consigne_nuit"}"""
    memo = dict(memo) if memo.get("cle") == n.cle else {"cle": n.cle}
    acts: list[tuple[str, object]] = []
    if etat["mode"] != "HEAT" or etat["eco"] or etat["consigne"] is None:
        return acts, memo  # chauffage arrêté ou en Eco : on n'y touche pas
    if memo.get("baissee") and not memo.get("remontee"):
        if maintenant >= n.remontee or n.sautee:  # c'est l'heure, ou un pic du matin vient d'être annoncé
            # On ne remet la consigne que si elle est encore celle de la nuit :
            # si tu l'as changée toi-même pendant la nuit, on n'y touche plus.
            if abs(etat["consigne"] - memo["consigne_nuit"]) <= 0.05:
                acts.append(("consigne", memo["consigne_base"]))
            memo["remontee"] = True
        return acts, memo
    if not memo.get("baissee") and not n.sautee and n.debut <= maintenant < n.remontee:
        base = round(etat["consigne"], 1)
        cible = max(PLANCHER, round(base - cfg["nuit"]["baisse"], 1))
        if cible < base - 0.05:
            acts.append(("consigne", cible))
            memo.update({"baissee": True, "consigne_base": base, "consigne_nuit": cible})
    return acts, memo


def journaliser(maintenant: datetime, phase: Phase, acts) -> None:
    """Journal public : seulement l'heure, l'événement (public), la météo et les actions.
    Aucune donnée de la maison (température intérieure, consigne, état du Nest)."""
    nouveau = not JOURNAL.exists()
    with open(JOURNAL, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if nouveau:
            w.writerow(["moment", "phase", "debut_evenement", "fin_evenement",
                        "temp_ext_prevue", "actions"])
        w.writerow([
            maintenant.isoformat(timespec="minutes"), phase.nom,
            phase.debut.isoformat(timespec="minutes"), phase.fin.isoformat(timespec="minutes"),
            "" if phase.temp_ext is None else phase.temp_ext,
            "; ".join(f"{a}={v}" for a, v in acts),
        ])


# --------------------------------------------------------------------------- statut et notifications

STATUT = ICI / "docs" / "statut.json"
JOURS = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]
MOIS = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août",
        "septembre", "octobre", "novembre", "décembre"]


def h(d: datetime) -> str:
    """6 h, 4 h 30"""
    d = d.astimezone(TZ)
    return f"{d.hour} h" if d.minute == 0 else f"{d.hour} h {d.minute:02d}"


def jour(d: datetime, maintenant: datetime | None = None) -> str:
    """« aujourd'hui », « demain » ou « mardi 15 décembre » (toujours la date si maintenant=None)."""
    d = d.astimezone(TZ).date()
    if maintenant is not None:
        m = maintenant.astimezone(TZ).date()
        if d == m:
            return "aujourd'hui"
        if d == m + timedelta(days=1):
            return "demain"
    return f"{JOURS[d.weekday()]} {'1er' if d.day == 1 else d.day} {MOIS[d.month - 1]}"


def deg(x: float) -> str:
    return f"{x:.1f}".replace(".0", "").replace(".", ",").replace("-", "−") + " °C"


def pendant_texte(cfg: dict, temp_ext: float | None) -> str:
    pc = cfg["pointe"]
    pendant = pc["pendant"]
    seuil = pc.get("seuil_grand_froid")
    if seuil is not None and temp_ext is not None and temp_ext < seuil:
        pendant = pc["consigne_grand_froid"]
    return "mode Eco" if pendant == "eco" else f"consigne à {deg(float(pendant))}"


def texte_nest(nest_etat: dict | None, defaut: float) -> str:
    """Ce que fait le Nest hors des pointes."""
    # Page publique : on ne donne pas la consigne en degrés (l'app privée l'affiche).
    if nest_etat is not None and nest_etat["mode"] != "HEAT":
        return "Le chauffage du Nest est désactivé."
    if nest_etat is not None and (nest_etat["eco"] or nest_etat["consigne"] is None):
        return "Le Nest est en mode Eco."
    return "Consigne habituelle maintenue."


def majuscule(s: str) -> str:
    return s[:1].upper() + s[1:]


def quand(d: datetime, maintenant: datetime) -> str:
    """« Ce soir, 22 h », « Cette nuit, 3 h 30 », « Demain, 6 h », « Jeudi 17 décembre, 4 h »."""
    d, m = d.astimezone(TZ), maintenant.astimezone(TZ)
    if d.date() == m.date():
        mot = "Cette nuit" if d.hour < 6 and m.hour < 6 else "Ce soir" if d.hour >= 18 else "Aujourd'hui"
    elif d.date() == m.date() + timedelta(days=1):
        mot = "Cette nuit" if d.hour < 6 and m.hour >= 18 else "Demain"
    else:
        mot = jour(d).capitalize()
    return f"{mot}, {h(d)}"


def changements_prevus(maintenant: datetime, evts, cfg: dict, memo_nuit: dict | None = None,
                       temp_fn=temperature_prevue, heures: int = 48) -> list[dict]:
    """Prochains changements que le script fera au thermostat (48 prochaines heures).
    Textes relatifs à ta consigne habituelle (page publique) ; « ecart » sert à l'app privée
    pour afficher la consigne en degrés (None : mode Eco ou consigne fixe)."""
    memo_nuit = memo_nuit or {}
    limite = maintenant + timedelta(hours=heures)
    items = []

    def ajouter(moment, type_, libelle, texte, ecart):
        if maintenant < moment <= limite:
            items.append({"moment": moment.isoformat(timespec="minutes"), "type": type_,
                          "quand": quand(moment, maintenant), "libelle": libelle,
                          "texte": texte, "ecart": ecart})

    if nuit_active(cfg):
        baisse = cfg["nuit"]["baisse"]
        m = maintenant.astimezone(TZ)
        for k in (-1, 0, 1, 2):
            n = nuit_du_soir(m.date() + timedelta(days=k), evts, cfg, temp_fn)
            if n.sautee:
                if not (memo_nuit.get("cle") == n.cle and memo_nuit.get("baissee")):
                    ajouter(n.debut, "sans_nuit", "Pas de baisse cette nuit",
                            "Pic le lendemain matin : le préchauffage remplace la baisse de nuit.", None)
                    continue
                # baisse déjà faite, puis pic annoncé : la remontée se fait au prochain passage
                continue
            if n.debut > maintenant:
                ajouter(n.debut, "nuit", "Baisse pour la nuit",
                        f"Consigne habituelle − {deg(baisse)}.", -baisse)
                ajouter(n.remontee, "remontee", "Remontée",
                        f"Consigne habituelle, pour une maison réchauffée à {h(n.lever)}.", 0.0)
            elif memo_nuit.get("cle") == n.cle and memo_nuit.get("baissee") and not memo_nuit.get("remontee"):
                ajouter(n.remontee, "remontee", "Remontée",
                        f"Consigne habituelle, pour une maison réchauffée à {h(n.lever)}.", 0.0)

    hausse = cfg["prechauffage"]["hausse"]
    for debut, fin in evts:
        if fin <= maintenant or debut > limite:
            continue
        t = temp_fn(debut, cfg)
        t = None if t is None else round(t)
        dp = debut - timedelta(hours=heures_prechauffage(t, cfg))
        ajouter(dp, "prechauffage", "Préchauffage", f"Consigne habituelle + {deg(hausse)} jusqu'au pic.", hausse)
        ajouter(debut, "pointe", "Début du pic",
                f"{majuscule(pendant_texte(cfg, t))} jusqu'à {h(fin)}.", None)
        ajouter(fin, "retour", "Fin du pic", "Retour à la consigne habituelle.", 0.0)
    items.sort(key=lambda x: x["moment"])
    return items[:8]


def calculer_statut(maintenant, evts, phase, cfg, temp_fn=temperature_prevue, note=None,
                    nest_etat: dict | None = None, base: float | None = None,
                    nuit: Nuit | None = None, memo_nuit: dict | None = None, eco_voulu: bool = False) -> dict:
    actuelle = (nest_etat["consigne"] if nest_etat and not nest_etat["eco"] and nest_etat["consigne"] is not None
                else cfg["consigne_normale"])
    normale = base if base is not None else actuelle
    cible = normale + cfg["prechauffage"]["hausse"]
    prochains = []
    for debut, fin in evts:
        if debut > maintenant and debut < maintenant + timedelta(days=7):
            t = temp_fn(debut, cfg)
            t = None if t is None else round(t)  # arrondi : évite un nouveau statut à chaque prévision
            hp = heures_prechauffage(t, cfg)
            prochains.append({
                "debut": debut.isoformat(), "fin": fin.isoformat(),
                "texte": f"{jour(debut, maintenant).capitalize()}, de {h(debut)} à {h(fin)}",
                "prechauffage": f"Préchauffage (+{deg(cfg['prechauffage']['hausse'])}) dès {h(debut - timedelta(hours=hp))}"
                                + (f" ({deg(t)} prévu)" if t is not None else ""),
                "temp_ext": t,
            })
    recents = [{"debut": d.isoformat(), "fin": f.isoformat(),
                "texte": f"{jour(d).capitalize()}, de {h(d)} à {h(f)}"}
               for d, f in evts if f <= maintenant][-8:][::-1]

    if phase is not None and phase.nom == "pointe":
        etat, titre = "pointe", f"Pic en cours jusqu'à {h(phase.fin)}"
        details = [f"Chauffage réduit ({pendant_texte(cfg, phase.temp_ext)}).",
                   f"Retour à la consigne habituelle à {h(phase.fin)}."]
    elif phase is not None and phase.nom == "prechauffage" and eco_voulu:
        etat, titre = "annonce", f"Pic prévu {jour(phase.debut, maintenant)} de {h(phase.debut)} à {h(phase.fin)}"
        details = ["Le Nest reste en mode Eco : pas de préchauffage."]
    elif phase is not None and phase.nom == "retour" and eco_voulu:
        etat, titre = "retour", f"Pic terminé à {h(phase.fin)}"
        details = ["Le Nest reste en mode Eco."]
    elif phase is not None and phase.nom == "prechauffage":
        etat, titre = "prechauffage", f"Préchauffage avant le pic de {h(phase.debut)}"
        details = [f"Consigne montée de {deg(cfg['prechauffage']['hausse'])} jusqu'à {h(phase.debut)}.",
                   f"Puis {pendant_texte(cfg, phase.temp_ext)} de {h(phase.debut)} à {h(phase.fin)}."]
    elif phase is not None and phase.nom == "retour":
        etat, titre = "retour", f"Pic terminé à {h(phase.fin)}"
        details = ["Retour à la consigne habituelle."]
    elif (nuit is not None and memo_nuit and memo_nuit.get("cle") == nuit.cle
          and memo_nuit.get("baissee") and not memo_nuit.get("remontee")):
        etat, titre = "nuit", f"Nuit : consigne baissée de {deg(cfg['nuit']['baisse'])}"
        details = [f"Remontée à {h(nuit.remontee)}, pour une maison réchauffée à {h(nuit.lever)}."]
        if prochains:
            details.append(f"Prochain pic : {prochains[0]['texte'][0].lower()}{prochains[0]['texte'][1:]}.")
    elif prochains:
        p0 = prochains[0]
        d0 = datetime.fromisoformat(p0["debut"])
        etat = "annonce"
        titre = f"Pic prévu {jour(d0, maintenant)} de {h(d0)} à {h(datetime.fromisoformat(p0['fin']))}"
        details = [f"{p0['prechauffage']}, puis {pendant_texte(cfg, p0['temp_ext'])} pendant le pic.",
                   "D'ici là : " + texte_nest(nest_etat, normale)[0].lower() + texte_nest(nest_etat, normale)[1:]]
    else:
        etat, titre = "aucun", "Aucun pic prévu"
        details = [texte_nest(nest_etat, normale)]
    if note:
        details.append(note)
    return {"etat": etat, "titre": titre, "details": details,
            "prochains": prochains, "recents": recents,
            "changements": changements_prevus(maintenant, evts, cfg, memo_nuit, temp_fn)}


def lire_statut() -> dict:
    try:
        return json.loads(STATUT.read_text(encoding="utf-8"))
    except Exception:
        return {}


def notifier(titre: str, message: str, priorite: int = 3, tags: list | None = None) -> None:
    sujet = os.environ.get("NTFY_TOPIC", "").strip()
    if not sujet:
        return
    corps = {"topic": sujet, "title": titre, "message": message, "priority": priorite,
             "tags": tags or [], "click": "https://julienmiron.ca/chauffage-flexd/"}
    try:
        requete("https://ntfy.sh/", methode="POST", donnees=json.dumps(corps).encode(),
                entetes={"Content-Type": "application/json"})
    except Exception as e:
        print(f"Notification non envoyée : {e}")


def publier_statut(statut: dict, maintenant: datetime, ecrire: bool) -> None:
    """Écrit docs/statut.json si quelque chose a changé et envoie les notifications."""
    ancien = lire_statut()
    statut.setdefault("echecs", 0)
    cles = ("etat", "titre", "details", "prochains", "recents", "changements", "memoire")
    if all(ancien.get(k) == statut.get(k) for k in cles):
        if ancien.get("echecs", 0) == statut["echecs"]:
            return
        statut["depuis"] = ancien.get("depuis")  # seul le compteur d'échecs change
    else:
        statut["depuis"] = maintenant.isoformat(timespec="minutes")
    print(f"Statut : {statut['titre']} — {' '.join(statut['details'])}")
    if not ecrire:
        return
    STATUT.parent.mkdir(exist_ok=True)
    STATUT.write_text(json.dumps(statut, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")

    deja = {p["debut"] for p in ancien.get("prochains", [])}
    for p in statut["prochains"]:
        if p["debut"] not in deja:
            notifier(f"Pic annoncé : {p['texte'].lower()}", p["prechauffage"] + ".", 4, ["warning"])
    if statut["etat"] != ancien.get("etat"):
        icones = {"prechauffage": ["fire"], "pointe": ["zap"], "retour": ["white_check_mark"],
                  "erreur": ["rotating_light"], "pause": ["pause_button"]}
        if statut["etat"] in icones:
            notifier(statut["titre"], " ".join(statut["details"]),
                     5 if statut["etat"] == "erreur" else 3, icones[statut["etat"]])
        elif ancien.get("etat") == "erreur":
            notifier("Chauffage Flex D : tout refonctionne", statut["titre"] + ".", 3, ["white_check_mark"])


# --------------------------------------------------------------------------- principal

def executer(maintenant: datetime, cfg: dict, simulation: bool) -> tuple[dict, list]:
    evts = evenements(cfg["offre"])
    if os.environ.get("EVENEMENT_TEST"):  # essai : « début/fin » en ISO 8601
        debut, fin = os.environ["EVENEMENT_TEST"].split("/")
        evts = sorted(evts + [(datetime.fromisoformat(debut), datetime.fromisoformat(fin))])
    a_venir = [e for e in evts if e[1] > maintenant - timedelta(hours=2)]
    print(f"{maintenant:%Y-%m-%d %H:%M} — événements {cfg['offre']} à venir : "
          + (", ".join(f"{d:%d/%m %H:%M}–{f:%H:%M}" for d, f in a_venir) or "aucun"))

    phase = phase_actuelle(maintenant, evts, cfg)
    nuit = nuit_en_cours(maintenant, evts, cfg)
    # Lue AVANT l'état du Nest : l'app met le Nest en Eco, puis écrit la programmation.
    prog = lire_prog_eco()
    nest = Nest(os.environ["NEST_PROJET"], os.environ["NEST_CLIENT_ID"],
                os.environ["NEST_CLIENT_SECRET"], os.environ["NEST_REFRESH_TOKEN"],
                os.environ.get("NEST_APPAREIL") or None)
    etat = nest.etat()  # jamais affiché dans les journaux : ils sont publics

    # Mode Eco activé dans l'app, avec ou sans heure de fin (jamais écrite dans les journaux).
    eco_voulu, actions_eco = False, []
    if prog is not None:
        if prog.fin is not None and maintenant >= prog.fin:
            if phase is not None and phase.nom == "pointe":
                pass  # le pic garde l'Eco ; le retour le quittera, puis la programmation sera effacée
            else:
                if etat["eco"] and phase is None:
                    actions_eco = [("eco", False)]
                    print(f"{'[simulation] ' if simulation else ''}eco (fin programmée)")
                    if not simulation:
                        nest.eco(False)  # le Nest revient à la consigne d'avant l'Eco
                        etat = nest.etat()
                        notifier("Fin du mode Eco", "Retour à la consigne d'avant l'Eco.", 3, ["white_check_mark"])
                if not simulation:
                    effacer_prog_eco()
        elif etat["eco"]:
            eco_voulu = True
        elif maintenant - prog.modifiee > timedelta(minutes=10):
            # Eco quitté ailleurs (Google Home, thermostat) : la programmation ne sert plus.
            if not simulation:
                effacer_prog_eco()

    ancienne = lire_statut().get("memoire") or {}
    # Mémoire de la nuit en cours (baisse faite ? consigne d'avant la nuit ?), gardée dans docs/statut.json.
    memo_nuit = dict(ancienne.get("nuit") or {})
    if nuit is None or memo_nuit.get("cle") != nuit.cle:
        memo_nuit = {} if nuit is None else {"cle": nuit.cle}
    nuit_baissee = bool(memo_nuit.get("baissee") and not memo_nuit.get("remontee"))

    # Consigne de base = celle que tu avais juste avant l'événement, gardée dans docs/statut.json.
    memoire, base = {}, None
    if phase is not None:
        cle = phase.debut.isoformat()
        if ancienne.get("evenement") == cle:
            base = ancienne.get("consigne_base")
        elif nuit_baissee:
            # Pic annoncé après la baisse de nuit : la consigne habituelle est celle d'avant la nuit.
            base = memo_nuit.get("consigne_base")
        elif phase.nom in ("prechauffage", "pointe") and not etat["eco"] and etat["consigne"] is not None:
            base = round(etat["consigne"], 1)
        if base is None:
            base = cfg["consigne_normale"]
        if nuit_baissee:
            memo_nuit["remontee"] = True  # le préchauffage remplace la remontée de nuit
        memoire = {"evenement": cle, "consigne_base": base}

    def statut(note=None):
        st = calculer_statut(maintenant, evts, phase, cfg, note=note or note_essai(), nest_etat=etat, base=base,
                             nuit=nuit, memo_nuit=memo_nuit, eco_voulu=eco_voulu)
        st["memoire"] = dict(memoire, nuit=memo_nuit) if memo_nuit else memoire
        return st

    if actions_eco:
        return statut(), actions_eco

    if phase is None and nuit is not None:
        if etat["mode"] != "HEAT":
            print("Nuit, mais le Nest n'est pas en mode chauffage : on n'y touche pas.")
            return statut(), []
        acts, nouveau = actions_nuit(nuit, maintenant, etat, memo_nuit, cfg)
        memo_nuit.clear()
        memo_nuit.update(nouveau)
        print(f"Nuit du {nuit.cle} : baisse à {nuit.debut:%H:%M}, remontée à {nuit.remontee:%H:%M}, "
              f"lever à {nuit.lever:%H:%M}" + (" (pas de baisse : pic du matin)" if nuit.sautee else ""))
        if not acts:
            print("Rien à changer pour la nuit.")
        for action, valeur in acts:
            print(f"{'[simulation] ' if simulation else ''}{action} (nuit)")  # valeur non affichée : journaux publics
            if not simulation:
                getattr(nest, action)(valeur)
        if acts and not simulation:
            nom = "remontee" if memo_nuit.get("remontee") else "nuit"
            journaliser(maintenant, Phase(nom, nuit.debut, nuit.lever), acts)
        return statut(), acts

    if phase is None:
        print("Hors préchauffage, pointe, retour et nuit : rien à faire.")
        return statut(), []
    print(f"Phase : {phase.nom} (événement {phase.debut:%d/%m %H:%M}–{phase.fin:%H:%M}, "
          f"temp. ext. prévue {phase.temp_ext}, préchauffage {phase.heures_prechauffage} h)")
    if etat["mode"] != "HEAT":
        print("Le Nest n'est pas en mode chauffage : on n'y touche pas.")
        return statut("Le Nest n'est pas en mode chauffage : aucune action."), []
    if eco_voulu:
        print("Mode Eco voulu dans l'app : on n'y touche pas.")
        return statut(), []

    acts = actions_voulues(phase, etat, cfg, base)
    if not acts:
        print("Le Nest est déjà dans l'état voulu.")
    for action, valeur in acts:
        print(f"{'[simulation] ' if simulation else ''}{action}")  # valeur non affichée : journaux publics
        if not simulation:
            getattr(nest, action)(valeur)
    if acts and not simulation:
        journaliser(maintenant, phase, acts)
    return statut(), acts


def note_essai() -> str | None:
    return "Essai : pic fictif (variable EVENEMENT_TEST)." if os.environ.get("EVENEMENT_TEST") else None


def main() -> int:
    simulation = os.environ.get("SIMULATION", "").strip() in {"1", "oui", "true"}
    # Un événement fictif (EVENEMENT_TEST) agit pour vrai : seuls la simulation et une heure simulée
    # empêchent d'écrire le statut et d'envoyer les notifications.
    essai = simulation or bool(os.environ.get("MAINTENANT"))
    maintenant = (datetime.fromisoformat(os.environ["MAINTENANT"]) if os.environ.get("MAINTENANT")
                  else datetime.now(TZ))
    if os.environ.get("PAUSE", "").strip() in {"1", "oui", "true"}:
        print("PAUSE active : rien à faire.")
        publier_statut({"etat": "pause", "titre": "Automatisation en pause",
                        "details": ["Le script ne touche pas au thermostat (variable PAUSE)."],
                        "prochains": [], "recents": [], "changements": []}, maintenant, not essai)
        return 0
    try:
        cfg = lire_config()
        statut, _ = executer(maintenant, cfg, simulation)
    except Exception as e:
        message = str(e)[:300]
        print(f"Erreur : {message}")
        ancien = lire_statut()
        echecs = ancien.get("echecs", 0) + 1
        if echecs < 2 and not essai and ancien:
            # Premier échec : souvent une panne passagère (Google, Hydro-Québec). On attend le
            # prochain passage avant d'afficher une erreur et d'envoyer une notification.
            ancien["echecs"] = echecs
            STATUT.write_text(json.dumps(ancien, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
            print("Premier échec : on réessaiera au prochain passage.")
            return 0
        publier_statut({"etat": "erreur", "titre": "Erreur du script de chauffage",
                        "details": [message, "Le thermostat garde son dernier réglage."],
                        "prochains": lire_statut().get("prochains", []),
                        "recents": lire_statut().get("recents", []),
                        "changements": lire_statut().get("changements", []),
                        "memoire": lire_statut().get("memoire", {}), "echecs": echecs}, maintenant, not essai)
        raise
    publier_statut(statut, maintenant, not essai)
    return 0


if __name__ == "__main__":
    sys.exit(main())
