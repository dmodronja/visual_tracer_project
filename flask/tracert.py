# TRACERT.PY - script di tracciamento posizione host
import os
import re
import json
import gzip
import math
import time
import shutil
import socket
import ipaddress
import threading
import subprocess
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from flask import Flask, render_template, jsonify, request
import geoip2.database
import geoip2.errors
import webbrowser

app = Flask(__name__)

# Cartella corrente dello script
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# Database IP GeoLite e percorsi
DATABASE_DIR = os.path.join(BASE_DIR, "..", "database")
DB_FILE_NAME = 'GeoLite2-City.mmdb'
DB_PATH = os.path.join(DATABASE_DIR, DB_FILE_NAME)
URL_DATABASE = "https://cdn.jsdelivr.net/npm/geolite2-city/GeoLite2-City.mmdb.gz"

# Percorso lista città e configurazione utente
LIST_PATH = os.path.join(BASE_DIR, "city_list.json")
CONFIG_PATH = os.path.join(BASE_DIR, "..", "user", "user.config")

# Parametri del tracciamento
TRACERT_TIMEOUT_MS = 500    # attesa per ogni sonda (default Windows: 4000)
TRACERT_MAX_SALTI = 20      # salti massimi (default Windows: 30)
MAX_SALTI_MUTI = 3          # interrompe dopo N salti consecutivi senza risposta
DNS_TIMEOUT_S = 1.5         # attesa massima per i DNS inversi a fine tracert
DNS_WORKERS = 8             # DNS inversi eseguiti in parallelo
PING_CONTEGGIO = 3          # ping alla destinazione (in parallelo al tracert) per misurarne l'RTT
PING_TIMEOUT_MS = 500

# Parametri di precisione
KM_PER_MS_RTT = 100         # luce in fibra ~200 km/ms -> max 100 km per ms di RTT (andata e ritorno)
TOLLERANZA_KM = 150         # margine per l'approssimazione di user.config
GEOIP_ANCORA_KM = 50        # GeoLite diventa punto di riferimento solo con città nota e raggio <= 50 km
MAX_RAGGIO_GEOIP_KM = 250   # oltre questo raggio (o senza città) GeoLite conosce solo il Paese

RE_RIGA_SALTO = re.compile(r'^\s*\d+\s')
RE_IP = re.compile(r'\b(?:[0-9]{1,3}\.){3}[0-9]{1,3}\b')
RE_RTT = re.compile(r'<?(\d+)\s*ms')
# Codice città seguito da numeri ("mil01", "fra3", "mxp64", "lhr25c"); almeno 3 lettere
RE_PREFISSO_CITTA = re.compile(r'^([a-z]{3,})\d+[a-z]{0,2}$')
RE_TARGET_VALIDO = re.compile(r'^[A-Za-z0-9][A-Za-z0-9.\-:]*$')

# Lista città caricata una sola volta all'avvio
with open(LIST_PATH, "r", encoding="utf-8") as f:
    DIZIONARIO_CITTA_HOST = json.load(f)

# Reader GeoLite aperto una sola volta (il database può essere scaricato dopo l'import)
_reader = None
_reader_lock = threading.Lock()

def get_reader():
    global _reader
    with _reader_lock:
        if _reader is None and os.path.exists(DB_PATH):
            _reader = geoip2.database.Reader(DB_PATH)
    return _reader

# Metodo di verifica match hostname con dizionario
# Riconosce sia "mil" sia i codici con numeri attaccati ("mil01", "fra3", "lhr25")
# Il dominio registrato (ultime due etichette, es. "fastwebnet.it") viene ignorato:
# non indica mai la città del router e genera falsi positivi ("gen", "tor", "bar"...)
def analizza_hostname(hostname):
    etichette = hostname.lower().rstrip('.').split('.')
    if len(etichette) <= 2:
        return None
    for etichetta in etichette[:-2]:
        for parte in re.split(r'[^a-z0-9]', etichetta):
            if parte in DIZIONARIO_CITTA_HOST:
                return DIZIONARIO_CITTA_HOST[parte]
            prefisso = RE_PREFISSO_CITTA.match(parte)
            if prefisso and prefisso.group(1) in DIZIONARIO_CITTA_HOST:
                return DIZIONARIO_CITTA_HOST[prefisso.group(1)]
    # Router di un Internet Exchange: il dominio stesso indica la città
    return INTERNET_EXCHANGE.get(".".join(etichette[-2:]))

# Domini degli Internet Exchange (punti di interscambio tra operatori) con sede unica
INTERNET_EXCHANGE = {
    "mix-it.net": {"lat": 45.4642, "lon": 9.1900, "city": "Milano (MIX)"},
    "namex.it":   {"lat": 41.9028, "lon": 12.4964, "city": "Roma (NaMeX)"},
    "top-ix.org": {"lat": 45.0703, "lon": 7.6869, "city": "Torino (TOP-IX)"},
    "vsix.it":    {"lat": 45.4064, "lon": 11.8768, "city": "Padova (VSIX)"},
    "ams-ix.net": {"lat": 52.3676, "lon": 4.9041, "city": "Amsterdam (AMS-IX)"},
}

# Funzione di lettura file configurazione utente
# Restituisce (lat, lon) come float, oppure None se non configurato
def leggi_configurazione():
    variabili = {}
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            for riga in f:
                if '=' in riga:
                    nome, valore = riga.split("=", 1)
                    variabili[nome.strip()] = valore.strip()
    except OSError:
        return None
    try:
        return float(variabili["LAT"]), float(variabili["LONG"])
    except (KeyError, ValueError):
        return None

# Funzione controllo database IP
def controlla_e_scarica_database():
    if not os.path.exists(DB_PATH):
        print("⚠️ Database degli IP non trovato.")
        print("Download (64 MB)...")

        file_compresso = os.path.join(BASE_DIR, 'GeoLite2-City.mmdb.gz')

        try:
            with urllib.request.urlopen(URL_DATABASE) as response, open(file_compresso, 'wb') as out_file:
                shutil.copyfileobj(response, out_file)
            print("Download completato. Estrazione database...")

            with gzip.open(file_compresso, 'rb') as f_in, open(DB_PATH, 'wb') as f_out:
                shutil.copyfileobj(f_in, f_out)

            os.remove(file_compresso)
            print(f"Database salvato in: {DB_PATH}")

        except Exception as e:
            print(f"Errore durante il download.")
    else:
        print(f"Database degli IP esistente.")

# Distanza in km tra due coordinate (formula dell'emisenoverso)
def distanza_km(lat1, lon1, lat2, lon2):
    r = 6371
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))

# DNS inverso (eseguito in parallelo nel pool)
def dns_inverso(ip):
    try:
        return socket.gethostbyaddr(ip)[0]
    except OSError:
        return None

# RTT minimo verso la destinazione con il ping di Windows (eseguito in parallelo nel pool).
# Serve quando il tracert non raggiunge la destinazione. Restituisce ms oppure None.
def ping_rtt(ip):
    comando = ["ping", "-n", str(PING_CONTEGGIO), "-w", str(PING_TIMEOUT_MS), ip]
    try:
        uscita = subprocess.run(
            comando, capture_output=True, text=True, errors="replace",
            timeout=PING_CONTEGGIO * (PING_TIMEOUT_MS / 1000 + 1),
            creationflags=subprocess.CREATE_NO_WINDOW,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    # Solo le righe di risposta valide (contengono "TTL="), non il riepilogo finale
    valori = [int(x) for riga in uscita.splitlines() if "TTL=" in riga.upper()
              for x in RE_RTT.findall(riga)]
    return min(valori) if valori else None

# Localizzazione tramite database MaxMind locale
def geolocalizza_geoip(ip):
    reader = get_reader()
    if reader is None:
        return None
    try:
        r = reader.city(ip)
    except (geoip2.errors.AddressNotFoundError, ValueError):
        return None
    if r.location.latitude is None or r.location.longitude is None:
        return None
    return {
        "lat": r.location.latitude,
        "lon": r.location.longitude,
        "luogo": r.city.name or r.country.name or "Nodo Internet",
        "citta": r.city.name,
        "paese": r.country.iso_code,
        "raggio": r.location.accuracy_radius or 1000,
    }

# Funzione di localizzazione di un singolo salto
# utente: (lat, lon) da user.config oppure None
# ancora: ultimo punto AFFIDABILE (LAN utente, città dal nome host, GeoLite con raggio piccolo).
#         Le posizioni GeoLite approssimative (es. router di dorsale registrati nella sede
#         dell'operatore) vengono mostrate ma non diventano mai ancora, così un singolo
#         errore del database non si propaga ai salti successivi e alla destinazione.
# in_internet: True se è già stato attraversato almeno un IP pubblico
# destinazione: True per l'ultimo nodo (aggiunge indicazioni su CDN/anycast)
def localizza_salto(salto, hostname, utente, ancora, in_internet, destinazione=False):
    ip = salto["ip"]
    indirizzo = ipaddress.ip_address(ip)
    riferimento = ancora or ({"lat": utente[0], "lon": utente[1], "luogo": "Vicino all'utente",
                              "paese": None} if utente else None)

    # IP non pubblici
    if not indirizzo.is_global:
        # Prima di Internet: LAN dell'utente
        if not in_internet and indirizzo.is_private:
            if utente is None:
                return None
            return {
                "lat": utente[0], "lon": utente[1], "luogo": "MyCity (mia LAN)",
                "nota": None, "paese": None, "ancora": True, "ip": ip, "dns": None,
            }
        # Dopo Internet (o CGNAT 100.64.0.0/10): rete interna del provider,
        # posizionata sull'ultimo punto affidabile
        if riferimento is None:
            return None
        return {
            "lat": riferimento["lat"], "lon": riferimento["lon"], "luogo": "Rete interna del provider",
            "nota": None, "paese": None, "ancora": False, "ip": ip, "dns": None,
        }

    geo = geolocalizza_geoip(ip)
    candidato = None

    # 1) Codice città nel nome host: fonte più precisa
    if hostname:
        citta = analizza_hostname(hostname)
        if citta:
            candidato = {
                "lat": citta["lat"], "lon": citta["lon"], "luogo": citta["city"],
                "nota": None, "paese": geo["paese"] if geo else None, "ancora": True,
            }

    # 2) Fallback su GeoLite, valutandone l'accuratezza dichiarata
    if candidato is None and geo:
        ha_citta = geo["citta"] is not None
        if ha_citta and geo["raggio"] <= GEOIP_ANCORA_KM:
            # Città nota con raggio piccolo: affidabile
            candidato = {
                "lat": geo["lat"], "lon": geo["lon"], "luogo": geo["luogo"],
                "nota": None, "paese": geo["paese"], "ancora": True,
            }
        elif ha_citta and geo["raggio"] <= MAX_RAGGIO_GEOIP_KM:
            # Città indicata ma incerta: mostrata, non usata come riferimento
            candidato = {
                "lat": geo["lat"], "lon": geo["lon"], "luogo": geo["luogo"],
                "nota": f"GeoLite, non verificata, ±{geo['raggio']} km",
                "paese": geo["paese"], "ancora": False,
            }
        else:
            # GeoLite conosce solo il Paese (coordinate = centro del Paese).
            # Se il riferimento è nello stesso Paese (o dentro il raggio dichiarato),
            # il nodo è con buona probabilità vicino al riferimento, non al centro del Paese.
            paese = geo["paese"] or "?"
            stesso_paese = riferimento and (
                (riferimento["paese"] and riferimento["paese"] == geo["paese"])
                or distanza_km(riferimento["lat"], riferimento["lon"], geo["lat"], geo["lon"]) <= geo["raggio"]
            )
            if stesso_paese:
                candidato = {
                    "lat": riferimento["lat"], "lon": riferimento["lon"],
                    "luogo": f"{paese}, città sconosciuta",
                    "nota": f"mostrata vicino a {riferimento['luogo']}",
                    "paese": geo["paese"], "ancora": False,
                }
            else:
                candidato = {
                    "lat": geo["lat"], "lon": geo["lon"],
                    "luogo": f"{paese}, città sconosciuta",
                    "nota": "",
                    "paese": geo["paese"], "ancora": False,
                }

    if candidato is None:
        return None

    # 3) Vincolo fisico sul tempo di risposta: con RTT di X ms il nodo non può
    #    trovarsi a più di X * 100 km dall'utente. Le posizioni impossibili vengono scartate.
    if utente and salto["rtt"] is not None:
        limite = salto["rtt"] * KM_PER_MS_RTT + TOLLERANZA_KM
        if distanza_km(utente[0], utente[1], candidato["lat"], candidato["lon"]) > limite:
            nota = f"{candidato['luogo']} incompatibile con RTT di {salto['rtt']} ms"
            if destinazione:
                nota += "; probabile CDN / anycast."
            candidato.update({
                "lat": riferimento["lat"], "lon": riferimento["lon"],
                "luogo": f"Entro {round(limite)} km da qui.",
                "nota": nota, "ancora": False,
            })

    candidato["ip"] = ip
    candidato["dns"] = hostname
    return candidato

# Esegue tracert leggendo l'output riga per riga.
# I DNS inversi partono in parallelo appena un IP compare.
# Appena l'intestazione rivela l'IP di destinazione parte anche il ping (per il suo RTT).
# Restituisce (salti, ip_destinazione, futuro_ping)
def esegui_tracert(target, pool):
    comando = ["tracert", "-d", "-w", str(TRACERT_TIMEOUT_MS), "-h", str(TRACERT_MAX_SALTI), target]
    proc = subprocess.Popen(
        comando, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, errors="replace", creationflags=subprocess.CREATE_NO_WINDOW,
    )
    salti = []
    visti = set()
    muti = 0
    ip_destinazione = None
    ping = dns_destinazione = None
    try:
        for riga in proc.stdout:
            # Intestazione: contiene l'IP di destinazione
            if not RE_RIGA_SALTO.match(riga):
                if ip_destinazione is None:
                    trovato = RE_IP.search(riga)
                    if trovato:
                        ip_destinazione = trovato.group(0)
                        ping = pool.submit(ping_rtt, ip_destinazione)
                        dns_destinazione = pool.submit(dns_inverso, ip_destinazione)
                continue
            ip_match = RE_IP.search(riga)
            if not ip_match:
                muti += 1
                if muti >= MAX_SALTI_MUTI:
                    break   # destinazione che non risponde: inutile attendere fino all'ultimo salto
                continue
            muti = 0

            ip = ip_match.group(0)
            try:
                indirizzo = ipaddress.ip_address(ip)
            except ValueError:
                continue
            if ip in visti:
                continue
            visti.add(ip)

            rtt_misurati = [int(x) for x in RE_RTT.findall(riga.replace(ip, ""))]
            if ip == ip_destinazione:
                dns = dns_destinazione
            else:
                dns = pool.submit(dns_inverso, ip) if indirizzo.is_global else None
            salti.append({"ip": ip, "rtt": min(rtt_misurati) if rtt_misurati else None, "dns": dns})
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()
    return salti, ip_destinazione, ping, dns_destinazione

# Attende un risultato del pool entro la scadenza comune
def attendi(futuro, scadenza):
    if futuro is None:
        return None
    try:
        return futuro.result(timeout=max(0, scadenza - time.monotonic()))
    except Exception:
        return None

# Comando traceroute
def traceroute(target):
    print(f"Tracciamento verso: {target} in corso...")
    utente = leggi_configurazione()
    pool = ThreadPoolExecutor(max_workers=DNS_WORKERS)
    try:
        salti, ip_destinazione, ping, dns_destinazione = esegui_tracert(target, pool)

        # Destinazione non raggiunta dal tracert (CDN e firewall spesso non rispondono):
        # viene aggiunta comunque come ultimo nodo, localizzata con nome host, GeoLite e ping.
        raggiunta = bool(salti) and salti[-1]["ip"] == ip_destinazione
        if (ip_destinazione and not raggiunta
                and ipaddress.ip_address(ip_destinazione).is_global):
            salti.append({"ip": ip_destinazione, "rtt": None, "dns": dns_destinazione,
                          "non_raggiunta": True})

        scadenza = time.monotonic() + DNS_TIMEOUT_S
        rtt_ping = attendi(ping, scadenza)
        percorso_geografico = []
        ancora = None
        in_internet = False
        for i, salto in enumerate(salti):
            hostname = attendi(salto["dns"], scadenza)
            ultimo = i == len(salti) - 1 and salto["ip"] == ip_destinazione
            if ultimo and rtt_ping is not None:
                salto["rtt"] = rtt_ping if salto["rtt"] is None else min(salto["rtt"], rtt_ping)

            info = localizza_salto(salto, hostname, utente, ancora, in_internet, destinazione=ultimo)
            if ipaddress.ip_address(salto["ip"]).is_global:
                in_internet = True
            if info is None:
                continue
            if info["ancora"]:
                ancora = info

            note = [n for n in (info["nota"],
                                "non raggiunta dal tracert" if salto.get("non_raggiunta") else None) if n]
            percorso_geografico.append({
                "lat": info["lat"],
                "lon": info["lon"],
                "city": f"{info['luogo']} ({'; '.join(note)})" if note else info["luogo"],
                "ip": info["ip"],
                "dns": info.get("dns"),
            })
        return percorso_geografico
    finally:
        # Non attende i DNS inversi rimasti appesi
        pool.shutdown(wait=False, cancel_futures=True)

# =========================================================================
# ROTTE DI FLASK
# =========================================================================
@app.route('/')
def home():
    # Caricamento interfaccia web
    return render_template('index.html')

@app.route('/traccia', methods=['POST'])
def ricevi_richiesta():
    # Riceve la richiesta JSON inviata via JavaScript dal browser
    dati = request.get_json(silent=True) or {}
    target = str(dati.get('target', 'google.com')).strip()

    # Accetta solo hostname/IP (evita opzioni o comandi iniettati in tracert)
    if not RE_TARGET_VALIDO.match(target) or len(target) > 253:
        return jsonify([]), 400

    # Esegue il tracciamento e restituisce la lista di coordinate al frontend
    risultato = traceroute(target)
    return jsonify(risultato)

if __name__ == '__main__':
    # Controllo database IP e avvio applicazione
    controlla_e_scarica_database()
    webbrowser.open_new("http://127.0.0.1:5000")
    app.run(debug=False, port=5000)
