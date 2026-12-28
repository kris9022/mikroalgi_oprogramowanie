from labjack import ljm
import time
import threading
import os
import sys
import atexit
import ctypes
import json
import socket
import numpy as np
 
import dashboard   # dashboard.py leży w tym samym folderze co ten program
 
from prompt_toolkit import PromptSession
from prompt_toolkit.completion import NestedCompleter, Completer
from prompt_toolkit.auto_suggest import AutoSuggestFromHistory
from prompt_toolkit.patch_stdout import patch_stdout
 
# gamerules
# gniazdka (True = włączone przy starcie). Co jest do którego podpięte: SOCKET_LABELS niżej.
# Wszystkie gniazdka, także grzałka (7), startują dokładnie tak, jak ustawiono poniżej.
gamerule_socket1 = False               # POMPKA WODY (cykl przerw: gamerule_pump_* niżej)
gamerule_socket2 = False
gamerule_socket3 = False
gamerule_socket4 = False
gamerule_socket5 = False
gamerule_socket6 = False
gamerule_socket7 = True               # grzałka
gamerule_socket8 = True               # światło
gamerule_do_measurements = True        # default = True   (False = pomiary wstrzymane)
gamerule_do_terminal_measure = False   # default = False  (True = pokazuj pomiary w terminalu)
gamerule_measure_interval = 1          # default = 1      (co ile sekund mikropomiar)
gamerule_save_interval = 60            # default = 60     (co ile sekund średnia trafia do CSV)
gamerule_target_temp = None            # default = None   (None = termostat wyłączony, liczba = temperatura docelowa [°C])
# cykl pompki (gniazdko PUMP_SOCKET): co gamerule_pump_period sekund pompka stoi gamerule_pump_off sekund
gamerule_pump_cycle = True             # default = True   (False = pompka pracuje bez przerw)
gamerule_pump_period = 300             # default = 300    (co ile sekund przerwa, 300 = co 5 minut)
gamerule_pump_off = 30                 # default = 30     (jak długo trwa przerwa [s])
 
# ================== PINY ==================
# CO2 (wyjście PWM) na FIO7. T7 nie mierzy tu impulsów sprzętowo, więc robi to osobny wątek.
CO2_PIN = "FIO7"
 
# AS7341 (I2C) na liniach MIO: SCL na MIO1, SDA na MIO0 (potwierdzone test_i2c.py).
I2C_SCL_DIO = 21     # MIO1
I2C_SDA_DIO = 20     # MIO0
 
# DS18B20 (1-Wire, rezystor ok. 4,7 kΩ między DQ a VS)
ONEWIRE_DIO = 6      # FIO6
 
# Wejścia analogowe
AIN_TURBIDITY = "AIN0"   # mętność
AIN_AMBIENT = "AIN1"     # światło z zewnątrz
AIN_OXYGEN = "AIN2"      # tlen
AIN_PH = "AIN3"          # pH
 
# ============ UKŁAD GNIAZDEK (jedyne miejsce do zmian przy przepinaniu) ============
# numer gniazdka -> wyjście T7. Przekaźniki są aktywne stanem niskim (0 V / stan niski = ON).
SOCKET_PINS = {1: "FIO5", 2: "FIO4", 3: "FIO3", 4: "FIO2", 5: "FIO1", 6: "FIO0", 7: "DAC1", 8: "DAC0"}
# opisy tylko do wyświetlania w dashboardzie (nic nie zmieniają w działaniu)
SOCKET_LABELS = {1: "pompka wody", 7: "grzałka", 8: "światło"}
# role, które program zna: który numer to światło, grzałka, a który pompka
LIGHT_SOCKET = 8     # /gamerule_light, "light" od mózgu, pas lampy na wykresie
HEATER_SOCKET = 7    # termostat i zabezpieczenie temperatury (/gamerule_heater)
PUMP_SOCKET = 1      # pompka wody: dla niej działa cykl przerw (gamerule_pump_*), pas pompki na wykresie
HEATER_MAX_TEMP = 35.0   # [°C] przy poprawnym odczycie od tej temperatury grzałka wyłącza się sama
# ====================================================================================
 
RELAYS_ACTIVE_LOW = True
RELAY_DACS = [pin for pin in SOCKET_PINS.values() if pin.startswith("DAC")]
RELAY_PINS = [pin for pin in SOCKET_PINS.values() if pin.startswith("FIO")]
DAC_OFF = 5.0 if RELAYS_ACTIVE_LOW else 0.0
DIO_OFF = 1 if RELAYS_ACTIVE_LOW else 0
 
SOCKET_GAMERULES = {f"gamerule_socket{n}": pin for n, pin in SOCKET_PINS.items()}
LIGHT_RULE = f"gamerule_socket{LIGHT_SOCKET}"
HEATER_RULE = f"gamerule_socket{HEATER_SOCKET}"
PUMP_RULE = f"gamerule_socket{PUMP_SOCKET}"
# stare nazwy nadal działają jako skróty
GAMERULE_ALIASES = {"gamerule_light": LIGHT_RULE, "gamerule_heater": HEATER_RULE, "gamerule_pump": PUMP_RULE}
 
pump_paused = False      # True = pompka chwilowo odcięta przez cykl (jej gamerule dalej zostaje true)
pump_cycle_start = time.monotonic()
 
 
def light_on():
    return bool(globals()[LIGHT_RULE])
 
 
def heater_on():
    return bool(globals()[HEATER_RULE])
 
 
# Watchdog T7: sam wyłącza przekaźniki, gdy program przestanie się odzywać
WATCHDOG_USE = True
WATCHDOG_TIMEOUT_S = 30
 
# Połączenie z programem sterującym ("mózgiem", mozg.py) przez gniazdo TCP.
# Ten program zostaje jedynym, który rozmawia z LabJackiem; mózg tylko wysyła do niego komendy.
BRAIN_ENABLE = True
BRAIN_HOST = "127.0.0.1"    # tylko ten komputer. Inny adres (np. "0.0.0.0") wpuszcza do sterowania całą sieć!
BRAIN_PORT = 5555
BRAIN_TIMEOUT_S = 600       # tyle sekund ciszy od mózgu i wracamy do bezpiecznej temperatury
TARGET_TEMP_MIN = 20.0      # granice temperatury docelowej tylko dla mózgu (komendy i dashboard ustawią dowolną)
TARGET_TEMP_MAX = 32.0
SAFE_TARGET_TEMP = 28.0     # temperatura, do której wracamy, gdy mózg przestanie się odzywać
TEMP_HYSTERESIS = 0.5       # termostat: włącza grzałkę poniżej cel-0,5, wyłącza powyżej cel+0,5
 
# Wykresy na żywo w przeglądarce. Dane (surowy pomiar co gamerule_measure_interval) są tylko w pamięci:
# po zamknięciu programu znikają. Sterowanie gamerules z przeglądarki działa tylko na tym komputerze.
DASH_ENABLE = True
DASH_CONTROL = True         # przycisk "Sterowanie" w przeglądarce (False = sam podgląd)
DASH_HOST = "127.0.0.1"     # "0.0.0.0" = podgląd także z telefonu/innego komputera w tej samej sieci
DASH_PORT = 8050            # adres: http://127.0.0.1:8050
HISTORY_ROWS = 86400        # ile ostatnich pomiarów trzymać (przy pomiarze co 1 s = 24 godziny, ok. 24 MB)
 
# Kanały zapisywane do wykresów, KOLEJNOŚĆ musi się zgadzać z live.add(...) w take_measurement
LIVE_CHANNELS = ["v", "od750", "od680", "ph", "temp", "target_temp", "oxygen", "ppm", "lux",
                 "light", "heater", "f1", "f2", "f3", "f4", "f5", "f6", "f7", "f8", "clear", "nir",
                 "ntu", "v_ph", "v_ox", "v_amb",
                 *[f"socket{n}" for n in SOCKET_PINS]]      # stan każdego gniazdka (pasy na wykresach)
 
# Jeden wykres = jeden czujnik. "modes" to pozycje w okienku nad wykresem (+ "wszystkie naraz").
# series: key (z LIVE_CHANNELS), label, color, unit, dec (miejsca po przecinku)
#         opcjonalnie from + mul/add: wartość liczona w przeglądarce jako from*mul+add
# bands: numery gniazdek rysowane domyślnie jako półprzezroczysty pas (kiedy włączone).
#        W przeglądarce można to zmienić przyciskiem "Pasy" nad każdym wykresem (zapis w dashboard_pasy.json).
def mode(label, *series):
    return {"label": label, "series": list(series)}
 
 
def line(key, label, color, unit="", dec=2, **extra):
    return {"key": key, "label": label, "color": color, "unit": unit, "dec": dec, **extra}
 
 
PANELS = [
    {"title": "Czujnik mętności", "modes": [
        mode("napięcie [V]", line("v", "napięcie", "#7048e8", "V", 3)),
        mode("OD", line("od750", "OD750", "#2f9e44", dec=3), line("od680", "OD680", "#1c7ed6", dec=3)),
        mode("NTU", line("ntu", "mętność", "#e8590c", "NTU", 1))]},
    {"title": "Temperatura (DS18B20, cyfrowy)", "modes": [
        mode("°C", line("temp", "zmierzona", "#e8590c", "°C"), line("target_temp", "docelowa", "#868e96", "°C", 1))],
     "bands": [HEATER_SOCKET]},
    {"title": "Czujnik pH", "modes": [
        mode("pH", line("ph", "pH", "#ae3ec9")),
        mode("napięcie [V]", line("v_ph", "napięcie", "#f08c00", "V", 3))]},
    {"title": "Czujnik tlenu", "modes": [
        mode("mg/l", line("oxygen", "tlen", "#1098ad", "mg/l")),
        mode("napięcie [V]", line("v_ox", "napięcie", "#c2255c", "V", 3))]},
    {"title": "Czujnik CO2 (cyfrowy, PWM)", "modes": [
        mode("ppm", line("ppm", "CO2", "#2f9e44", "ppm", 0)),
        # czas stanu wysokiego w okresie ok. 1 s, odwrotność wzoru ppm = (czas_ms - 2) * 5
        mode("szerokość impulsu [ms]", line("pulse", "impuls", "#7048e8", "ms", 1, **{"from": "ppm"}, mul=0.2, add=2))]},
    {"title": "Światło z zewnątrz", "modes": [
        mode("lux", line("lux", "natężenie", "#f08c00", "lux", 0)),
        mode("napięcie [V]", line("v_amb", "napięcie", "#7048e8", "V", 3))],
     "bands": [LIGHT_SOCKET]},
    {"title": "Widmo AS7341 (cyfrowy)", "modes": [
        mode("kolory F1-F8 [zliczenia]",
            {"key": "f1", "label": "415 nm", "color": "#7b3fe4", "unit": "", "dec": 1},
            {"key": "f2", "label": "445 nm", "color": "#2a50e8", "unit": "", "dec": 1},
            {"key": "f3", "label": "480 nm", "color": "#1aa3d9", "unit": "", "dec": 1},
            {"key": "f4", "label": "515 nm", "color": "#2fb344", "unit": "", "dec": 1},
            {"key": "f5", "label": "555 nm", "color": "#8fb800", "unit": "", "dec": 1},
            {"key": "f6", "label": "590 nm", "color": "#f59f00", "unit": "", "dec": 1},
            {"key": "f7", "label": "630 nm", "color": "#e03131", "unit": "", "dec": 1},
            {"key": "f8", "label": "680 nm", "color": "#7a1f1f", "unit": "", "dec": 1}),
        mode("Clear i NIR [zliczenia]",
            line("clear", "Clear", "#868e96", dec=1), line("nir", "NIR", "#c2255c", dec=1))]},
]
live = dashboard.LiveBuffer(LIVE_CHANNELS, HISTORY_ROWS)
# ==========================================
 
# kalibracja pH
CAL_V = [1.483377, 1.739278, 1.911137]   # napięcia dla buforów
CAL_PH = [4.01, 7.00, 9.21]
PH_COEFFS = np.polyfit(CAL_V, CAL_PH, 2)
 
# kalibracja mętności: Chlorella, rozcieńczenia 0-100 (napięcie z AIN0 i OD ze spektrofotometru)
ALGAE_CAL_V = [3.8322, 3.7932, 3.7881, 3.5582, 3.4521, 3.3463, 3.0840, 2.8556, 2.6601]
ALGAE_CAL_OD680 = [0.000, 0.195, 0.358, 0.805, 1.129, 1.429, 2.062, 2.651, 3.133]
ALGAE_CAL_OD750 = [0.000, 0.165, 0.296, 0.625, 0.835, 0.992, 1.273, 1.476, 1.601]
OD680_COEFFS = np.polyfit(ALGAE_CAL_V, ALGAE_CAL_OD680, 1)   # prosta
OD750_COEFFS = np.polyfit(ALGAE_CAL_V, ALGAE_CAL_OD750, 2)   # parabola (OD750 się wypłaszcza)
NTU_COEFFS = [-1120.4, 5742.3, -4352.9]                      # wzór producenta (DFRobot SEN0189)
CAL_V_MIN = 2.6    # poniżej tego napięcia jesteśmy poza zakresem kalibracji (rozcieńcz próbkę)
 
# zapis liczb do CSV: True = przecinek dziesiętny (polski Excel), False = kropka
DECIMAL_COMMA = False
 
 
def num(value, digits):
    """Liczba jako tekst z podaną liczbą miejsc po przecinku."""
    text = f"{value:.{digits}f}"
    return text.replace(".", ",") if DECIMAL_COMMA else text
 
 
def turbidity_values(v):
    """Z napięcia AIN0 liczy mętność [NTU] oraz OD680 i OD750 (nie mniej niż 0)."""
    ntu = max(0.0, float(np.polyval(NTU_COEFFS, v)))
    od680 = max(0.0, float(np.polyval(OD680_COEFFS, v)))
    od750 = max(0.0, float(np.polyval(OD750_COEFFS, v)))
    return ntu, od680, od750
 
CSV_FILE = f"pomiary_{time.strftime('%Y-%m-%d_%H-%M')}.csv"   # np. pomiary_2026-11-13_11-34.csv
stop_event = threading.Event()
 
 
# nazwy kolumn
COL_TIME = "czas"
COL_V = "napiecie_metnosc_[V]"
COL_NTU = "metnosc_[NTU]"
COL_OD680 = "od680"
COL_OD750 = "od750"
COL_PPM = "co2_[ppm]"
COL_LIGHT = "swiatlo_[0-1]"
COL_AMBIENT_LIGHT = "swiatlo_z_zewnatrz_[lux]"
COL_HEATER = "grzalka_[0-1]"
COL_SAMPLES = "liczba_probek"
COL_OXYGEN = "tlen_[mh/l]"
COL_PH = "ph_wody"
COL_TEMP = "temperatura_[C]"
COL_F1 = "Fiolet_[f1_415nm]"
COL_F2 = "Niebieski_[f2_445nm]"
COL_F3 = "Blekitny_[f3_480nm]"
COL_F4 = "Zielony_[f4_515nm]"
COL_F5 = "Zoltozielony_[f5_555nm]"
COL_F6 = "Pomaranczowy_[f6_590nm]"
COL_F7 = "Czerwony_[f7_630nm]"
COL_F8 = "Gleboka_czerwien_[f8_680nm]"
COL_CLEAR = "Bez_filtra_[Clear]"
COL_NIR = "Podczerwien_[NIR]"
 
 
pending = []   # pomiary czekające na zapis
 
 
AS7341_ADDR = 0x39
 
def i2c_go(handle):
    """Wykonuje transakcję i sprawdza, czy czujnik w ogóle odpowiedział."""
    ljm.eWriteName(handle, "I2C_GO", 1)
    if ljm.eReadName(handle, "I2C_ACKS") == 0:
        raise TimeoutError("brak odpowiedzi na I2C (ACK), sprawdź zasilanie, GND, SCL i SDA")
 
def i2c_write(handle, reg, data):
    payload = [reg] + list(data)
    ljm.eWriteName(handle, "I2C_NUM_BYTES_TX", len(payload))
    ljm.eWriteName(handle, "I2C_NUM_BYTES_RX", 0)
    ljm.eWriteNameByteArray(handle, "I2C_DATA_TX", len(payload), payload)
    i2c_go(handle)
 
def i2c_read(handle, reg, n):
    ljm.eWriteName(handle, "I2C_NUM_BYTES_TX", 1)
    ljm.eWriteName(handle, "I2C_NUM_BYTES_RX", n)
    ljm.eWriteNameByteArray(handle, "I2C_DATA_TX", 1, [reg])
    i2c_go(handle)
    return ljm.eReadNameByteArray(handle, "I2C_DATA_RX", n)
 
# Konfiguracje SMUX (20 bajtów od rejestru 0x00)
SMUX_F1_F4 = [0x30,0x01,0x00,0x00,0x00,0x42,0x00,0x00,0x50,0x00,
              0x00,0x00,0x20,0x04,0x00,0x30,0x01,0x50,0x00,0x06]
SMUX_F5_F8 = [0x00,0x00,0x00,0x40,0x02,0x00,0x10,0x03,0x50,0x10,
              0x03,0x00,0x00,0x00,0x24,0x00,0x00,0x50,0x00,0x06]
 
def as7341_init(handle, atime=100, astep=999, gain=3):
    i2c_write(handle, 0x80, [0x01])                        # PON
    time.sleep(0.01)
    i2c_write(handle, 0x81, [atime])                       # ATIME
    i2c_write(handle, 0xCA, [astep & 0xFF, astep >> 8])    # ASTEP
    i2c_write(handle, 0xAA, [gain])                        # gain (3 = 4x)
 
def as7341_measure(handle, smux):
    i2c_write(handle, 0x80, [0x01])                        # wyłącz pomiar
    i2c_write(handle, 0xAF, [0x10])                        # tryb zapisu SMUX
    i2c_write(handle, 0x00, smux)                          # konfiguracja SMUX
    i2c_write(handle, 0x80, [0x11])                        # PON + SMUXEN
    t0 = time.monotonic()
    while i2c_read(handle, 0x80, 1)[0] & 0x10:             # czekaj na koniec SMUX
        if time.monotonic() - t0 > 1: raise TimeoutError("SMUX")
        time.sleep(0.005)
    i2c_write(handle, 0x80, [0x03])                        # PON + SP_EN
    t0 = time.monotonic()
    while not (i2c_read(handle, 0xA3, 1)[0] & 0x40):       # czekaj na AVALID
        if time.monotonic() - t0 > 2: raise TimeoutError("AVALID")
        time.sleep(0.02)
    raw = i2c_read(handle, 0x95, 12)                       # CH0..CH5
    i2c_write(handle, 0x80, [0x01])
    return [raw[i] | (raw[i+1] << 8) for i in range(0, 12, 2)]
 
def read_spectrum(handle):
    for attempt in (1, 2):
        try:
            # druga próba: reset magistrali I2C przed każdą transakcją
            ljm.eWriteName(handle, "I2C_OPTIONS", 0 if attempt == 1 else 1)
            as7341_init(handle)      # po zaniku zasilania czujnik traci ustawienia
            a = as7341_measure(handle, SMUX_F1_F4)
            b = as7341_measure(handle, SMUX_F5_F8)
            return a[0], a[1], a[2], a[3], b[0], b[1], b[2], b[3], a[4], a[5]
        except (ljm.LJMError, TimeoutError) as e:
            print(f"AS7341: błąd odczytu, próba {attempt}/2 ({e})")
            try:
                ljm.eWriteName(handle, "I2C_OPTIONS", 1)
                i2c_write(handle, 0x80, [0x00])   # wyłącz czujnik, init włączy go od nowa
            except (ljm.LJMError, TimeoutError):
                pass
            time.sleep(0.05)
    return ("",) * 10
 
 
co2_last = None          # (ppm, czas odczytu)
 
def co2_loop(handle):
    """Mierzy PWM z czujnika CO2 przez częste odczytywanie stanu pinu."""
    global co2_last
    prev = t_rise = t_fall = None
    while not stop_event.is_set():
        try:
            state = int(ljm.eReadName(handle, CO2_PIN))
        except ljm.LJMError:
            prev = t_rise = t_fall = None
            stop_event.wait(1)
            continue
        now = time.perf_counter()
 
        if prev == 0 and state == 1:                  # początek nowego okresu
            if t_rise is not None and t_fall is not None:
                period = now - t_rise
                if 0.9 < period < 1.1:                # okres sygnału to ok. 1 s
                    ppm = ((t_fall - t_rise) / period * 1000 - 2) * 5
                    co2_last = (max(400, min(5000, ppm)), now)
            t_rise, t_fall = now, None
        elif prev == 1 and state == 0:
            t_fall = now
 
        prev = state
        time.sleep(0.001)
 
def read_co2():
    """Zwraca ppm albo None, gdy nie ma świeżego sygnału PWM."""
    last = co2_last
    if last is not None and time.perf_counter() - last[1] < 5:
        return last[0]
    return None
 
 
def apply_light():
    apply_socket(LIGHT_RULE)
 
 
def all_relays_off():
    """Wyłącza światło i wszystkie przekaźniki. Błąd jednego nie blokuje pozostałych."""
    outputs = [(dac, DAC_OFF) for dac in RELAY_DACS] + [(pin, DIO_OFF) for pin in RELAY_PINS]
    failed = []
    for name, value in outputs:
        try:
            ljm.eWriteName(handle, name, value)
        except ljm.LJMError:
            failed.append(name)
    if failed:
        print(f"UWAGA: nie udało się wyłączyć: {', '.join(failed)}")
 
 
def setup_watchdog(handle):
    """Ustawienia trafiają do pamięci flash T7, więc zapisujemy je tylko, gdy się różnią."""
    if not WATCHDOG_USE:
        if ljm.eReadName(handle, "WATCHDOG_ENABLE_DEFAULT"):
            ljm.eWriteName(handle, "WATCHDOG_ENABLE_DEFAULT", 0)
        return
 
    mask = 0                                    # bity DIO: FIO0 = 0 ... FIO5 = 5
    for pin in RELAY_PINS:
        mask |= 1 << int(pin[3:])
 
    settings = {
        "WATCHDOG_TIMEOUT_S_DEFAULT": WATCHDOG_TIMEOUT_S,
        "WATCHDOG_STRICT_ENABLE_DEFAULT": 0,
        "WATCHDOG_RESET_ENABLE_DEFAULT": 0,
        "WATCHDOG_DIO_ENABLE_DEFAULT": 1,
        "WATCHDOG_DIO_STATE_DEFAULT": mask if DIO_OFF else 0,  # stan "wyłączone"
        "WATCHDOG_DIO_DIRECTION_DEFAULT": mask,           # wyjścia
        "WATCHDOG_DIO_INHIBIT_DEFAULT": 0x7FFFFF ^ mask,  # pozostałych linii nie ruszaj
        "WATCHDOG_DAC0_ENABLE_DEFAULT": 1,
        "WATCHDOG_DAC0_DEFAULT": DAC_OFF,
        "WATCHDOG_DAC1_ENABLE_DEFAULT": 1,
        "WATCHDOG_DAC1_DEFAULT": DAC_OFF,
    }
    same = ljm.eReadName(handle, "WATCHDOG_ENABLE_DEFAULT") == 1 and all(
        abs(ljm.eReadName(handle, n) - v) < 0.01 for n, v in settings.items())
    if same:
        return
    ljm.eWriteName(handle, "WATCHDOG_ENABLE_DEFAULT", 0)
    for name, value in settings.items():
        ljm.eWriteName(handle, name, value)
    ljm.eWriteName(handle, "WATCHDOG_ENABLE_DEFAULT", 1)
 
 
def apply_socket(name):
    """Ustawia pin gniazdka zgodnie z jego gamerule (DAC: 0 V = ON, wyjścia cyfrowe: stan niski = ON).
    Pompka w przerwie cyklu jest fizycznie wyłączona, mimo że jej gamerule zostaje true."""
    on = bool(globals()[name]) and not (name == PUMP_RULE and pump_paused)
    pin = SOCKET_GAMERULES[name]
    if pin.startswith("DAC"):
        value = 5.0 - DAC_OFF if on else DAC_OFF
    else:
        value = 1 - DIO_OFF if on else DIO_OFF
    ljm.eWriteName(handle, pin, value)
 
 
def socket_on(n):
    """Faktyczny stan gniazdka (z uwzględnieniem przerwy pompki)."""
    on = bool(globals()[f"gamerule_socket{n}"])
    return on and not (n == PUMP_SOCKET and pump_paused)
 
 
def pump_cycle():
    """Pompka pracuje (okres - przerwa) sekund, potem stoi gamerule_pump_off sekund.
    Działa tylko, gdy gniazdko pompki jest włączone i gamerule_pump_cycle = true."""
    global pump_paused
    should_pause = False
    if gamerule_pump_cycle and 0 < gamerule_pump_off < gamerule_pump_period:
        phase = (time.monotonic() - pump_cycle_start) % gamerule_pump_period
        should_pause = phase >= gamerule_pump_period - gamerule_pump_off
    if should_pause != pump_paused:
        pump_paused = should_pause
        try:
            apply_socket(PUMP_RULE)
        except ljm.LJMError as e:
            print(f"Pompka: błąd przełączenia ({e})")
 
 
closed = False
 
def shutdown():
    """Bezpieczne zakończenie: przekaźniki off i zamknięcie połączenia (tylko raz)."""
    global closed, gamerule_target_temp
    if closed:
        return
    closed = True
    stop_event.set()
    gamerule_target_temp = None
    for name in SOCKET_GAMERULES:
        globals()[name] = False
    all_relays_off()
    ljm.close(handle)
    print("Przekaźniki wyłączone.")
 
 
def apply_heater():
    apply_socket(HEATER_RULE)
 
 
last_temp = None     # ostatni udany odczyt temperatury
temp_errors = 0      # nieudane odczyty z rzędu
last_temp_check = float("-inf")
 
def heater_safety(temp):
    """Wyłącza grzałkę przy przegrzaniu (poprawny odczyt >= HEATER_MAX_TEMP). Brak odczytu jej nie wyłącza."""
    global last_temp, temp_errors, last_temp_check
    last_temp_check = time.monotonic()
    if temp is None:
        temp_errors += 1
        if temp_errors >= 3:
            last_temp = None
    else:
        temp_errors = 0
        last_temp = temp
 
    # termostat: działa, gdy mózg (albo komenda /gamerule_target_temp) ustawił temperaturę docelową
    if gamerule_target_temp is not None and last_temp is not None and last_temp < HEATER_MAX_TEMP:
        if last_temp < gamerule_target_temp - TEMP_HYSTERESIS and not heater_on():
            globals()[HEATER_RULE] = True
            apply_heater()
        elif last_temp > gamerule_target_temp + TEMP_HYSTERESIS and heater_on():
            globals()[HEATER_RULE] = False
            apply_heater()
 
    if heater_on() and last_temp is not None and last_temp >= HEATER_MAX_TEMP:
        globals()[HEATER_RULE] = False
        apply_heater()
        print(f"UWAGA: grzałka wyłączona automatycznie (temperatura {last_temp:.2f} °C)")
 
 
def save_measurement(v, ppm, ambient_light, oxygen, ph, temp,
                     f1, f2, f3, f4, f5, f6, f7, f8, clear, nir, light, heater, count):
    ntu, od680, od750 = turbidity_values(v)
    temp_str = num(temp, 2) if temp is not None else ""
    ppm_str = num(ppm, 0) if ppm is not None else ""
    oxygen_str = num(oxygen, 2) if oxygen is not None else ""
    pending.append(
        f"{time.strftime('%Y-%m-%d %H:%M:%S')};{num(v, 4)};{num(ntu, 1)};{num(od680, 4)};{num(od750, 4)};{ppm_str};"
        f"{num(ambient_light, 0)};{oxygen_str};{num(ph, 2)};{temp_str};"
        f"{f1};{f2};{f3};{f4};{f5};{f6};{f7};{f8};{clear};{nir};{num(light, 2)};{num(heater, 2)};{count}\n"
    )
    new_file = not os.path.exists(CSV_FILE)
    try:
        with open(CSV_FILE, "a", encoding="utf-8") as f:
            if new_file:
                f.write(f"{COL_TIME};{COL_V};{COL_NTU};{COL_OD680};{COL_OD750};{COL_PPM};"
                        f"{COL_AMBIENT_LIGHT};{COL_OXYGEN};{COL_PH};{COL_TEMP};"
                        f"{COL_F1};{COL_F2};{COL_F3};{COL_F4};{COL_F5};{COL_F6};{COL_F7};{COL_F8};"
                        f"{COL_CLEAR};{COL_NIR};{COL_LIGHT};{COL_HEATER};{COL_SAMPLES}\n")
            f.writelines(pending)
        pending.clear()
    except PermissionError:
        print(f"{CSV_FILE} jest zajęty (Excel?). Zapiszę {len(pending)} pomiarów, gdy plik się zwolni.")
 
 
samples = []          # mikropomiary czekające na uśrednienie
last_state = None         # ostatnia zapisana (uśredniona) minuta, to widzi mózg
last_state_time = None    # kiedy (time.monotonic) ją zapisano
brain_active = False      # czy mózg się ostatnio odzywał
brain_last_contact = 0.0
window_start = 0.0    # czas pierwszego mikropomiaru w oknie
 
def average(values):
    """Średnia z pominięciem braków (None lub ""). Gdy nie ma żadnej wartości, zwraca None."""
    valid = [v for v in values if v is not None and v != ""]
    return sum(valid) / len(valid) if valid else None
 
 
def flush_samples():
    """Uśrednia zebrane mikropomiary i zapisuje jeden wiersz do CSV."""
    global last_state, last_state_time
    if not samples:
        return
    columns = [average(column) for column in zip(*samples)]
    v, ppm, lux, oxygen, ph, temp = columns[:6]
    spectrum = ["" if x is None else num(x, 1) for x in columns[6:16]]
    light, heater = columns[16:]
    if v < CAL_V_MIN:
        print(f"UWAGA: napięcie mętności {v:.3f} V poniżej zakresu kalibracji ({CAL_V_MIN} V), "
              f"OD jest niepewne, rozcieńcz próbkę.")
    ntu, od680, od750 = turbidity_values(v)
    last_state = {
        "czas": time.strftime("%Y-%m-%d %H:%M:%S"),
        "v": v, "ntu": ntu, "od680": od680, "od750": od750,
        "ph": ph, "temp": temp, "lux": lux, "oxygen": oxygen, "ppm": ppm,
        "light_avg": light, "heater_avg": heater, "samples": len(samples),
    }
    last_state_time = time.monotonic()
    save_measurement(v, ppm, lux, oxygen, ph, temp, *spectrum, light, heater, len(samples))
    samples.clear()
 
 
def start_temperature(handle):
    """DS18B20: start konwersji. Zwraca czas startu albo None przy błędzie."""
    try:
        ljm.eWriteName(handle, "ONEWIRE_FUNCTION", 0xCC)               # Skip ROM
        ljm.eWriteName(handle, "ONEWIRE_NUM_BYTES_TX", 1)
        ljm.eWriteName(handle, "ONEWIRE_NUM_BYTES_RX", 0)
        ljm.eWriteNameByteArray(handle, "ONEWIRE_DATA_TX", 1, [0x44])  # Convert T
        ljm.eWriteName(handle, "ONEWIRE_GO", 1)
        return time.monotonic()
    except ljm.LJMError as e:
        print(f"DS18B20: błąd startu konwersji ({e})")
        return None
 
 
def finish_temperature(handle, t_conv):
    """DS18B20: odczyt wyniku (min. 750 ms od startu). Zwraca °C albo None."""
    if t_conv is None:
        return None
    time.sleep(max(0, 0.75 - (time.monotonic() - t_conv)))
    try:
        ljm.eWriteName(handle, "ONEWIRE_FUNCTION", 0xCC)               # Skip ROM
        ljm.eWriteName(handle, "ONEWIRE_NUM_BYTES_TX", 1)
        ljm.eWriteName(handle, "ONEWIRE_NUM_BYTES_RX", 2)
        ljm.eWriteNameByteArray(handle, "ONEWIRE_DATA_TX", 1, [0xBE])  # Read Scratchpad
        ljm.eWriteName(handle, "ONEWIRE_GO", 1)
        d = ljm.eReadNameByteArray(handle, "ONEWIRE_DATA_RX", 2)
    except ljm.LJMError as e:
        print(f"DS18B20: błąd odczytu ({e})")
        return None
    raw = d[0] | (d[1] << 8)
    if raw & 0x8000:
        raw -= 0x10000
    if raw == 0x0550:      # 85.0 °C = wartość po resecie, konwersja się nie wykonała
        print("DS18B20: konwersja się nie wykonała (85.0 °C)")
        return None
    return round(raw / 16.0, 2)
 
 
def take_measurement(handle):
    # DS18B20: w czasie konwersji czytane są pozostałe czujniki
    t_conv = start_temperature(handle)
 
    v_turbidity = ljm.eReadName(handle, AIN_TURBIDITY)
    ppm = read_co2()
    v_ph = ljm.eReadName(handle, AIN_PH)
    v_ox = ljm.eReadName(handle, AIN_OXYGEN)
    v_ambient_light = ljm.eReadName(handle, AIN_AMBIENT)
 
    lux = v_ambient_light * 164 + 184
 
    ph = float(np.polyval(PH_COEFFS, v_ph))
 
 
    ntu, od680, od750 = turbidity_values(v_turbidity)
 
    f1, f2, f3, f4, f5, f6, f7, f8, clear, nir = read_spectrum(handle)
 
    temp = finish_temperature(handle, t_conv)
    heater_safety(temp)
 
 
    ox_T = 25
    c_cal = 14.652 - 0.41022*ox_T + 0.007991*ox_T**2 - 0.000077774*ox_T**3
    ox_mg_l = None      # bez temperatury nie da się policzyć tlenu
    if temp is not None:
        c_sat = 14.652 - 0.41022*temp + 0.007991*temp**2 - 0.000077774*temp**3
        ox_mg_l = c_sat * v_ox / (1.23*c_cal/7.54+0.035*(temp-ox_T))
 
    # surowy pomiar na wykresy na żywo (tylko pamięć, nie CSV)
    live.add(time.time(), [v_turbidity, od750, od680, ph, temp, gamerule_target_temp, ox_mg_l, ppm, lux,
                           int(light_on()), int(heater_on()),
                           f1, f2, f3, f4, f5, f6, f7, f8, clear, nir,
                           ntu, v_ph, v_ox, v_ambient_light,
                           *[int(socket_on(n)) for n in SOCKET_PINS]])
 
    samples.append((v_turbidity, ppm, lux, ox_mg_l, ph, temp,
                    f1, f2, f3, f4, f5, f6, f7, f8, clear, nir,
                    int(light_on()), int(heater_on())))
 
    if gamerule_do_terminal_measure:
        ppm_text = f"{ppm:.0f}" if ppm is not None else "brak"
        ox_text = f"{ox_mg_l:.2f}" if ox_mg_l is not None else "brak"
        print(f"{COL_V}={v_turbidity:.4f} | {COL_NTU}={ntu:.1f} | {COL_OD680}={od680:.4f} | {COL_OD750}={od750:.4f} | {COL_PPM}={ppm_text}  |"
              f"{COL_AMBIENT_LIGHT}={lux:.0f} | {COL_OXYGEN}={ox_text} | {COL_PH}={ph:.2f} | {COL_TEMP}={temp} | "
              f"{COL_F1}={f1} | {COL_F2}={f2} | {COL_F3}={f3} | {COL_F4}={f4} | "
              f"{COL_F5}={f5} | {COL_F6}={f6} | {COL_F7}={f7} | {COL_F8}={f8} | "
              f"{COL_CLEAR}={clear} | {COL_NIR}={nir} | {COL_LIGHT}={int(light_on())} | {COL_HEATER}={int(heater_on())}")
 
 
def measurement_loop(handle):
    global window_start, brain_active, gamerule_target_temp
    last_measure = time.monotonic() - gamerule_measure_interval  # pierwszy pomiar od razu
    last_ping = 0.0
    while not stop_event.is_set():
 
        # sygnał "program żyje" dla watchdoga (potrzebny przy długich odstępach pomiarów)
        if time.monotonic() - last_ping >= 5:
            last_ping = time.monotonic()
            try:
                ljm.eReadName(handle, "SERIAL_NUMBER")
                # przywraca gniazdka (poza światłem i grzałką), gdyby wyłączył je watchdog (np. po uśpieniu komputera)
                if not stop_event.is_set():
                    for name in SOCKET_GAMERULES:
                        if name not in (LIGHT_RULE, HEATER_RULE):
                            apply_socket(name)
            except ljm.LJMError as e:
                print(f"Brak łączności z T7 ({e})")
 
        # cykliczna przerwa pompki (gamerule_pump_period / gamerule_pump_off)
        pump_cycle()
 
        # mózg przestał się odzywać: wracamy do bezpiecznej temperatury (światło zostaje jak było)
        if brain_active and time.monotonic() - brain_last_contact > BRAIN_TIMEOUT_S:
            brain_active = False
            gamerule_target_temp = SAFE_TARGET_TEMP
            print(f"UWAGA: mózg milczy od {BRAIN_TIMEOUT_S} s, temperatura docelowa = {SAFE_TARGET_TEMP:g} °C")
 
        if not gamerule_do_measurements:
            last_measure = float("-inf")      # po wznowieniu pomiar od razu
            flush_samples()                   # zapisz to, co zebrane przed wstrzymaniem
        elif time.monotonic() - last_measure >= gamerule_measure_interval:
            last_measure = time.monotonic()
            if not samples:
                window_start = last_measure
            try:
                take_measurement(handle)
            except ljm.LJMError as e:
                print(f"Błąd pomiaru, spróbuję ponownie ({e})")
 
            # zapis, gdy następny mikropomiar wypadłby już poza okno
            next_measure = max(last_measure + gamerule_measure_interval, time.monotonic())
            if next_measure - window_start >= gamerule_save_interval:
                flush_samples()
 
        # kontrola grzałki działa też przy wstrzymanych pomiarach i długich odstępach
        if time.monotonic() - last_temp_check >= 5:
            try:
                heater_safety(finish_temperature(handle, start_temperature(handle)))
            except ljm.LJMError as e:
                print(f"Błąd kontroli grzałki ({e})")
 
        stop_event.wait(0.05)
 
    flush_samples()      # niepełne okno przy zamykaniu programu
 
 
def current_state():
    """Ostatnia zapisana minuta + to, co działa teraz (światło, grzałka, temperatura docelowa)."""
    state = dict(last_state) if last_state else None
    if state is not None:
        state["age_s"] = round(time.monotonic() - last_state_time, 1)
        state["light"] = int(light_on())
        state["heater"] = int(heater_on())
        state["target_temp"] = gamerule_target_temp
        for name in SOCKET_GAMERULES:
            state[name.removeprefix("gamerule_")] = int(globals()[name])
    return state
 
 
def brain_set(req):
    """Wykonuje komendę "set" od mózgu: światło, grzałka, gniazdka ("socket1"...) i temperatura docelowa."""
    global gamerule_target_temp
    if "light" in req:
        globals()[LIGHT_RULE] = bool(req["light"])
        apply_light()
    if "target_temp" in req:
        target = req["target_temp"]
        if target is None:
            gamerule_target_temp = None
        else:
            gamerule_target_temp = min(max(float(target), TARGET_TEMP_MIN), TARGET_TEMP_MAX)
    if "heater" in req:
        globals()[HEATER_RULE] = bool(req["heater"])
        apply_heater()
    for name in SOCKET_GAMERULES:
        key = name.removeprefix("gamerule_")
        if key in req:
            globals()[name] = bool(req[key])
            apply_socket(name)
    applied = {"light": int(light_on()), "heater": int(heater_on()), "target_temp": gamerule_target_temp}
    for name in SOCKET_GAMERULES:
        applied[name.removeprefix("gamerule_")] = int(globals()[name])
    return applied
 
 
def brain_request(line):
    """Jedna linia JSON od mózgu -> jedna odpowiedź. Komendy: get, set, ping."""
    global brain_active, brain_last_contact
    try:
        req = json.loads(line)
        cmd = req.get("cmd")
        brain_active = True
        brain_last_contact = time.monotonic()
        if cmd == "get":
            return {"ok": True, "state": current_state()}
        if cmd == "set":
            return {"ok": True, "applied": brain_set(req)}
        if cmd == "ping":
            return {"ok": True}
        return {"ok": False, "error": f"nieznana komenda: {cmd}"}
    except (ValueError, TypeError, AttributeError, ljm.LJMError) as e:
        print(f"Mózg: błędne polecenie ({e})")
        return {"ok": False, "error": str(e)}
 
 
def brain_server():
    """Wątek: nasłuchuje na BRAIN_HOST:BRAIN_PORT, obsługuje jedno połączenie naraz."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((BRAIN_HOST, BRAIN_PORT))
        srv.listen(1)
        srv.settimeout(1.0)
    except OSError as e:
        print(f"Serwer mózgu: nie mogę wystartować na {BRAIN_HOST}:{BRAIN_PORT} ({e})")
        srv.close()
        return
    print(f"Serwer mózgu nasłuchuje na {BRAIN_HOST}:{BRAIN_PORT}")
    while not stop_event.is_set():
        try:
            conn, _ = srv.accept()
        except socket.timeout:
            continue
        except OSError:
            break
        with conn:
            conn.settimeout(5)
            try:
                with conn.makefile("rw", encoding="utf-8", newline="\n") as f:
                    for line in f:
                        f.write(json.dumps(brain_request(line)) + "\n")
                        f.flush()
            except OSError:      # m.in. przekroczony czas rozmowy
                pass
    srv.close()
 
 
def handle_command(line, say=print):
    global gamerule_do_terminal_measure, gamerule_measure_interval
    global gamerule_save_interval, gamerule_target_temp
    global gamerule_do_measurements
    global gamerule_pump_cycle, gamerule_pump_period, gamerule_pump_off, pump_cycle_start
    line = line.strip()
    if not line:
        return
    if not line.startswith("/"):
        say("Komendy zaczynają się od / (np. /gamerule_light true)")
        return
    parts = line[1:].lower().split()
    if not parts:
        return
    name = parts[0]
    value = parts[1] if len(parts) > 1 else None
    name = GAMERULE_ALIASES.get(name, name)
    if name.startswith("socket") and name[6:].isdigit():      # /socket3 = /gamerule_socket3
        name = "gamerule_" + name
 
    if name in SOCKET_GAMERULES:
        if value is None:
            say(f"{name} = {globals()[name]}")
        elif value not in ("true", "false"):
            say("Wartość musi być true albo false.")
        else:
            globals()[name] = (value == "true")
            try:
                apply_socket(name)
                say(f"{name} set to {globals()[name]}")
            except ljm.LJMError as e:
                say(f"Nie udało się ustawić {SOCKET_GAMERULES[name]}: {e}")
 
    elif name == "sockets":
        for number, pin in SOCKET_PINS.items():
            label = SOCKET_LABELS.get(number)
            say(f"gniazdko {number} [{pin}]{' ' + label if label else ''}: "
                f"{'WŁĄCZONE' if globals()[f'gamerule_socket{number}'] else 'wyłączone'}")
 
    elif name == "gamerule_pump_cycle":
        if value is None:
            say(f"gamerule_pump_cycle = {gamerule_pump_cycle}")
        elif value in ("true", "false"):
            gamerule_pump_cycle = (value == "true")
            pump_cycle_start = time.monotonic()      # cykl liczy się od teraz: najpierw praca, potem przerwa
            say(f"gamerule_pump_cycle set to {gamerule_pump_cycle}")
        else:
            say("Wartość musi być true albo false.")
 
    elif name == "gamerule_pump_period":
        if value is None:
            say(f"gamerule_pump_period = {gamerule_pump_period:g} s")
        else:
            try:
                new_value = float(value.replace(",", "."))
                if new_value <= gamerule_pump_off:
                    say(f"Okres musi być dłuższy niż przerwa ({gamerule_pump_off:g} s).")
                else:
                    gamerule_pump_period = new_value
                    pump_cycle_start = time.monotonic()
                    say(f"gamerule_pump_period set to {gamerule_pump_period:g} s")
            except ValueError:
                say("Wartość musi być liczbą sekund.")
 
    elif name == "gamerule_pump_off":
        if value is None:
            say(f"gamerule_pump_off = {gamerule_pump_off:g} s")
        else:
            try:
                new_value = float(value.replace(",", "."))
                if new_value < 0 or new_value >= gamerule_pump_period:
                    say(f"Przerwa musi być od 0 do {gamerule_pump_period:g} s (krócej niż okres).")
                else:
                    gamerule_pump_off = new_value
                    pump_cycle_start = time.monotonic()
                    say(f"gamerule_pump_off set to {gamerule_pump_off:g} s")
            except ValueError:
                say("Wartość musi być liczbą sekund.")
 
    elif name == "gamerule_target_temp":
        if value is None:
            say(f"gamerule_target_temp = {gamerule_target_temp}")
        elif value in ("off", "none"):
            gamerule_target_temp = None
            say("gamerule_target_temp set to None (termostat wyłączony)")
        else:
            try:
                gamerule_target_temp = float(value.replace(",", "."))
                say(f"gamerule_target_temp set to {gamerule_target_temp:g} °C")
            except ValueError:
                say("Wartość musi być liczbą (°C) albo off.")
 
    elif name == "gamerule_do_measurements":
        if value is None:
            say(f"gamerule_do_measurements = {gamerule_do_measurements}")
        elif value in ("true", "false"):
            gamerule_do_measurements = (value == "true")
            say(f"gamerule_do_measurements set to {gamerule_do_measurements}")
        else:
            say("Wartość musi być true albo false.")
 
    elif name == "gamerule_do_terminal_measure":
        if value is None:
            say(f"gamerule_do_terminal_measure = {gamerule_do_terminal_measure}")
        elif value in ("true", "false"):
            gamerule_do_terminal_measure = (value == "true")
            say(f"gamerule_do_terminal_measure set to {gamerule_do_terminal_measure}")
        else:
            say("Wartość musi być true albo false.")
 
    elif name == "gamerule_measure_interval":
        if value is None:
            say(f"gamerule_measure_interval = {gamerule_measure_interval:g} s")
        else:
            try:
                new_value = float(value)
                if new_value < 1:
                    say("Minimalny odstęp to 1 sekunda.")
                else:
                    gamerule_measure_interval = new_value
                    say(f"gamerule_measure_interval set to {gamerule_measure_interval:g} s")
            except ValueError:
                say("Wartość musi być liczbą sekund (min. 1).")
 
    elif name == "gamerule_save_interval":
        if value is None:
            say(f"gamerule_save_interval = {gamerule_save_interval:g} s")
        else:
            try:
                new_value = float(value)
                if new_value < 1:
                    say("Minimalny odstęp to 1 sekunda.")
                else:
                    gamerule_save_interval = new_value
                    say(f"gamerule_save_interval set to {gamerule_save_interval:g} s")
            except ValueError:
                say("Wartość musi być liczbą sekund (min. 1).")
 
    else:
        say("/commands: "
              "/gamerule_socket1 ... /gamerule_socket8 <true/false> (też /socket1 ...), "
              "/gamerule_light, /gamerule_heater i /gamerule_pump (skróty do gniazdka światła, grzałki i pompki), "
              "/sockets, "
              "/gamerule_pump_cycle <true/false>, "
              "/gamerule_pump_period <s>, "
              "/gamerule_pump_off <s>, "
              "/gamerule_target_temp <°C/off>, "
              "/gamerule_do_measurements <true/false>, "
              "/gamerule_do_terminal_measure <true/false>, "
              "/gamerule_measure_interval <s>, "
              "/gamerule_save_interval <s>")
 
 
# ---- sterowanie z dashboardu: te same komendy i zabezpieczenia co w terminalu ----
def gamerule_values():
    names = [*SOCKET_GAMERULES, "gamerule_target_temp",
             "gamerule_pump_cycle", "gamerule_pump_period", "gamerule_pump_off",
             "gamerule_do_measurements", "gamerule_do_terminal_measure",
             "gamerule_measure_interval", "gamerule_save_interval"]
    return {name: globals()[name] for name in names}
 
 
def dashboard_command(line):
    """Wykonuje komendę z przeglądarki i zwraca komunikaty (widać je też w terminalu)."""
    messages = []
    handle_command(line, messages.append)
    for message in messages:
        print(f"[dashboard] {message}")
    return messages
 
 
handle = ljm.openS("T7", "ANY", "ANY")
 
# Od tego miejsca każde wyjście z programu (także przez błąd) wyłącza przekaźniki
atexit.register(shutdown)
ljm.eWriteName(handle, "DIO0_EF_ENABLE", 0)   # poprzednia wersja mierzyła tu CO2
all_relays_off()
setup_watchdog(handle)
for name in SOCKET_GAMERULES:      # stan startowy gniazdek z gamerules na górze pliku
    apply_socket(name)
 
# Windows: zamknięcie okna konsoli (X), wylogowanie lub wyłączanie systemu
if sys.platform == "win32":
    @ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_uint)
    def console_handler(event):
        if event in (2, 5, 6):
            stop_event.set()
            all_relays_off()
        return 0
    ctypes.windll.kernel32.SetConsoleCtrlHandler(console_handler, 1)
 
# I2C dla AS7341 (MIO1 = SCL, MIO0 = SDA)
ljm.eWriteName(handle, "I2C_SCL_DIONUM", I2C_SCL_DIO)
ljm.eWriteName(handle, "I2C_SDA_DIONUM", I2C_SDA_DIO)
ljm.eWriteName(handle, "I2C_SPEED_THROTTLE", 65516)  # ok. 100 kHz
ljm.eWriteName(handle, "I2C_OPTIONS", 0)
ljm.eWriteName(handle, "I2C_SLAVE_ADDRESS", AS7341_ADDR)
 
# 1-Wire dla DS18B20 (potrzebny rezystor ok. 4,7 kΩ między DQ a VS)
ljm.eWriteName(handle, "ONEWIRE_DQ_DIONUM", ONEWIRE_DIO)
ljm.eWriteName(handle, "ONEWIRE_OPTIONS", 0)
 
# Test komunikacji z AS7341
try:
    chip_id = i2c_read(handle, 0x92, 1)[0]                # rejestr ID
    print(f"AS7341 ID={hex(chip_id)}", "OK" if chip_id >> 2 == 0x09 else "nie ten czujnik")
except (ljm.LJMError, TimeoutError) as e:
    print(f"AS7341: {e}. Sprawdź kable na MIO0/MIO1 (SCL = MIO1, SDA = MIO0).")
 
worker = threading.Thread(target=measurement_loop, args=(handle,), daemon=True)
worker.start()
co2_worker = threading.Thread(target=co2_loop, args=(handle,), daemon=True)
co2_worker.start()
if BRAIN_ENABLE:
    brain_thread = threading.Thread(target=brain_server, daemon=True)
    brain_thread.start()
if DASH_ENABLE:
    labels = {f"gamerule_socket{n}": text for n, text in SOCKET_LABELS.items()}
    control = (gamerule_values, dashboard_command, labels) if DASH_CONTROL else None
    dashboard.start(live, PANELS, DASH_HOST, DASH_PORT, control=control,
                    sockets={n: SOCKET_LABELS.get(n) for n in SOCKET_PINS},
                    # domyślne kolory pasów: grzałka, światło i pompka mają stałe kolory, niezależnie od numeru gniazdka
                    default_colors={f"socket{HEATER_SOCKET}": "#e8590c", f"socket{LIGHT_SOCKET}": "#f5c542",
                                    f"socket{PUMP_SOCKET}": "#1c7ed6"})
 
# Podpowiedzi: komendy oraz wartości true/false
class SlashCompleter(Completer):
    def __init__(self, inner):
        self.inner = inner
 
    def get_completions(self, document, complete_event):
        if document.text_before_cursor.startswith("/"):
            yield from self.inner.get_completions(document, complete_event)
 
 
inner = NestedCompleter.from_nested_dict({
    **{"/" + rule: {"true": None, "false": None} for rule in SOCKET_GAMERULES},
    "/gamerule_light": {"true": None, "false": None},
    "/gamerule_heater": {"true": None, "false": None},
    "/gamerule_pump": {"true": None, "false": None},
    "/sockets": None,
    "/gamerule_pump_cycle": {"true": None, "false": None},
    "/gamerule_pump_period": {"300": None},
    "/gamerule_pump_off": {"30": None},
    "/gamerule_target_temp": {"off": None, "28": None},
    "/gamerule_do_measurements": {"true": None, "false": None},
    "/gamerule_do_terminal_measure": {"true": None, "false": None},
    "/gamerule_measure_interval": {"60": None, "1": None},
    "/gamerule_save_interval": {"60": None, "1": None},
})
session = PromptSession(completer=SlashCompleter(inner), auto_suggest=AutoSuggestFromHistory())
 
try:
    with patch_stdout():   # wypisywanie z wątku pomiarów nie psuje wpisywania
        while True:
            line = session.prompt("> ")
            handle_command(line)
except (KeyboardInterrupt, EOFError):
    pass
finally:
    stop_event.set()
    worker.join(timeout=3)
    co2_worker.join(timeout=2)
    shutdown()
 