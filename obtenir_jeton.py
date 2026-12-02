#!/usr/bin/env python3
"""Obtenir le jeton d'actualisation (refresh token) pour l'API Nest. À lancer une seule fois,
sur ton ordinateur : python3 obtenir_jeton.py

Il te faut :
  - l'identifiant du projet Device Access (console.nest.google.com/device-access) ;
  - l'ID client et le secret OAuth (Google Cloud, client « Application Web » avec
    l'URI de redirection https://www.google.com).
"""
import json
import urllib.parse
import urllib.request

REDIRECTION = "https://www.google.com"

projet = input("ID du projet Device Access : ").strip()
client_id = input("ID client OAuth : ").strip()
secret = input("Secret client OAuth : ").strip()

url = (f"https://nestservices.google.com/partnerconnections/{projet}/auth?"
       + urllib.parse.urlencode({
           "redirect_uri": REDIRECTION,
           "access_type": "offline",
           "prompt": "consent",
           "client_id": client_id,
           "response_type": "code",
           "scope": "https://www.googleapis.com/auth/sdm.service",
       }))
print("\n1. Ouvre cette adresse, choisis ton compte et autorise le thermostat :\n")
print(url)
print("\n2. Tu arriveras sur google.com. Copie toute l'adresse de la page (elle contient ?code=...).")
retour = input("\nAdresse (ou seulement le code) : ").strip()
code = urllib.parse.parse_qs(urllib.parse.urlparse(retour).query).get("code", [retour])[0]

req = urllib.request.Request("https://oauth2.googleapis.com/token", method="POST",
                             data=urllib.parse.urlencode({
                                 "client_id": client_id,
                                 "client_secret": secret,
                                 "code": code,
                                 "grant_type": "authorization_code",
                                 "redirect_uri": REDIRECTION,
                             }).encode())
with urllib.request.urlopen(req) as r:
    jetons = json.load(r)

req = urllib.request.Request(f"https://smartdevicemanagement.googleapis.com/v1/enterprises/{projet}/devices",
                             headers={"Authorization": f"Bearer {jetons['access_token']}"})
with urllib.request.urlopen(req) as r:
    appareils = json.load(r).get("devices", [])

print("\nAppareils trouvés :")
for a in appareils:
    t = a["traits"]
    print(f"  {a['type'].split('.')[-1]} — {a['name']} — "
          f"{t.get('sdm.devices.traits.Temperature', {}).get('ambientTemperatureCelsius')} °C")

print("\n3. Ajoute ces secrets au dépôt GitHub (Settings → Secrets and variables → Actions) :\n")
print(f"  NEST_PROJET         = {projet}")
print(f"  NEST_CLIENT_ID      = {client_id}")
print(f"  NEST_CLIENT_SECRET  = (ton secret)")
print(f"  NEST_REFRESH_TOKEN  = {jetons.get('refresh_token')}")
