#!/usr/bin/env python3
"""Ajuste le thermostat Nest autour des événements de pointe Flex D d'Hydro-Québec.

Le script est sans état : à chaque passage, il regarde l'heure, les événements
annoncés et l'état du Nest, puis décide quoi faire.

- Préchauffage : quelques heures avant un événement, consigne normale + hausse.
- Pointe : mode Eco (ou consigne réduite) pendant l'événement.
- Retour : dans l'heure qui suit, sortie d'Eco et consigne normale.
- Le reste du temps, le script ne touche à rien (tes réglages manuels sont respectés).

Variables d'environnement :
  NEST_PROJET, NEST_CLIENT_ID, NEST_CLIENT_SECRET, NEST_REFRESH_TOKEN  (obligatoires)
  NEST_APPAREIL   identifiant du thermostat (facultatif : sinon le premier trouvé)
  SIMULATION=1    affiche les décisions sans rien envoyer au Nest
  PAUSE=1         ne fait rien (variable de dépôt, pour suspendre l'automatisation)
  MAINTENANT      heure à simuler, ISO 8601 (tests seulement)
  EVENEMENT_TEST  événement fictif « début/fin » en ISO 8601 (tests seulement)
"""
from __future__ import annotations

import csv
import json
import os
import sys
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta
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
            methode: str | None = None) -> dict:
    req = urllib.request.Request(url, data=donnees, headers=entetes or {}, method=methode)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            corps = r.read()
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"{e.code} sur {url.split('?')[0]} : {e.read().decode(errors='replace')}") from e
    return json.loads(corps) if corps else {}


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
        d = requete(f"{URL_METEO}?{params}")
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


def actions_voulues(phase: Phase, etat: dict, cfg: dict) -> list[tuple[str, object]]:
    """Liste des commandes à envoyer, ex. [("eco", True), ("consigne", 21.0)]."""
    normale = cfg["consigne_normale"]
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


# --------------------------------------------------------------------------- principal

def main() -> int:
    if os.environ.get("PAUSE", "").strip() in {"1", "oui", "true"}:
        print("PAUSE active : rien à faire.")
        return 0
    simulation = os.environ.get("SIMULATION", "").strip() in {"1", "oui", "true"}
    cfg = lire_config()
    maintenant = (datetime.fromisoformat(os.environ["MAINTENANT"]) if os.environ.get("MAINTENANT")
                  else datetime.now(TZ))

    evts = evenements(cfg["offre"])
    if os.environ.get("EVENEMENT_TEST"):  # essai : « début/fin » en ISO 8601
        debut, fin = os.environ["EVENEMENT_TEST"].split("/")
        evts = sorted(evts + [(datetime.fromisoformat(debut), datetime.fromisoformat(fin))])
    a_venir = [e for e in evts if e[1] > maintenant - timedelta(hours=2)]
    print(f"{maintenant:%Y-%m-%d %H:%M} — événements {cfg['offre']} à venir : "
          + (", ".join(f"{d:%d/%m %H:%M}–{f:%H:%M}" for d, f in a_venir) or "aucun"))

    phase = phase_actuelle(maintenant, evts, cfg)
    if phase is None:
        print("Hors préchauffage, pointe et retour : rien à faire.")
        return 0
    print(f"Phase : {phase.nom} (événement {phase.debut:%d/%m %H:%M}–{phase.fin:%H:%M}, "
          f"temp. ext. prévue {phase.temp_ext}, préchauffage {phase.heures_prechauffage} h)")

    nest = Nest(os.environ["NEST_PROJET"], os.environ["NEST_CLIENT_ID"],
                os.environ["NEST_CLIENT_SECRET"], os.environ["NEST_REFRESH_TOKEN"],
                os.environ.get("NEST_APPAREIL") or None)
    etat = nest.etat()  # jamais affiché : les journaux d'exécution sont publics
    if etat["mode"] != "HEAT":
        print("Le Nest n'est pas en mode chauffage : on n'y touche pas.")
        return 0

    acts = actions_voulues(phase, etat, cfg)
    if not acts:
        print("Le Nest est déjà dans l'état voulu.")
        return 0
    for action, valeur in acts:
        print(f"{'[simulation] ' if simulation else ''}{action} → {valeur}")  # valeurs de config.toml
        if not simulation:
            getattr(nest, action)(valeur)
    if not simulation:
        journaliser(maintenant, phase, acts)
    return 0


if __name__ == "__main__":
    sys.exit(main())
