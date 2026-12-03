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


def calculer_statut(maintenant, evts, phase, cfg, temp_fn=temperature_prevue, note=None,
                    nest_etat: dict | None = None, base: float | None = None) -> dict:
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
    elif phase is not None and phase.nom == "prechauffage":
        etat, titre = "prechauffage", f"Préchauffage avant le pic de {h(phase.debut)}"
        details = [f"Consigne montée de {deg(cfg['prechauffage']['hausse'])} jusqu'à {h(phase.debut)}.",
                   f"Puis {pendant_texte(cfg, phase.temp_ext)} de {h(phase.debut)} à {h(phase.fin)}."]
    elif phase is not None and phase.nom == "retour":
        etat, titre = "retour", f"Pic terminé à {h(phase.fin)}"
        details = ["Retour à la consigne habituelle."]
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
            "prochains": prochains, "recents": recents}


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
    cles = ("etat", "titre", "details", "prochains", "recents", "memoire")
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
    nest = Nest(os.environ["NEST_PROJET"], os.environ["NEST_CLIENT_ID"],
                os.environ["NEST_CLIENT_SECRET"], os.environ["NEST_REFRESH_TOKEN"],
                os.environ.get("NEST_APPAREIL") or None)
    etat = nest.etat()  # jamais affiché dans les journaux : ils sont publics

    # Consigne de base = celle que tu avais juste avant l'événement, gardée dans docs/statut.json.
    memoire, base = {}, None
    if phase is not None:
        cle = phase.debut.isoformat()
        ancienne = lire_statut().get("memoire") or {}
        if ancienne.get("evenement") == cle:
            base = ancienne.get("consigne_base")
        elif phase.nom in ("prechauffage", "pointe") and not etat["eco"] and etat["consigne"] is not None:
            base = round(etat["consigne"], 1)
        if base is None:
            base = cfg["consigne_normale"]
        memoire = {"evenement": cle, "consigne_base": base}

    def statut(note=None):
        st = calculer_statut(maintenant, evts, phase, cfg, note=note or note_essai(), nest_etat=etat, base=base)
        st["memoire"] = memoire
        return st

    if phase is None:
        print("Hors préchauffage, pointe et retour : rien à faire.")
        return statut(), []
    print(f"Phase : {phase.nom} (événement {phase.debut:%d/%m %H:%M}–{phase.fin:%H:%M}, "
          f"temp. ext. prévue {phase.temp_ext}, préchauffage {phase.heures_prechauffage} h)")
    if etat["mode"] != "HEAT":
        print("Le Nest n'est pas en mode chauffage : on n'y touche pas.")
        return statut("Le Nest n'est pas en mode chauffage : aucune action."), []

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
                        "prochains": [], "recents": []}, maintenant, not essai)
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
                        "memoire": lire_statut().get("memoire", {}), "echecs": echecs}, maintenant, not essai)
        raise
    publier_statut(statut, maintenant, not essai)
    return 0


if __name__ == "__main__":
    sys.exit(main())
