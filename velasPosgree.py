import time
import requests
from iqoptionapi.stable_api import IQ_Option
from datetime import datetime
import psycopg2
from psycopg2.extras import execute_values
import sys
import numpy as np

# ============================================
# CONFIGURACIÓN
# ============================================

# --- DATOS DE CONEXION ---
# RECOMENDACION: Usa variables de entorno para no exponer credenciales
IQ_EMAIL = "iqoption.signalss@gmail.com"
IQ_PASSWORD = "Rolo880710*2024"

# --- TELEGRAM ---
TELEGRAM_TOKEN = "8403266609:AAEBEnN1i72-7kYbd2dsZtEjSuhsrxkjQ7c"
TELEGRAM_CHAT_ID = "1589398506"

# --- CONFIGURACION DE POSTGRESQL ---
DB_CONFIG = {
    "host": "69.169.102.33",
    "port": "5432",
    "database": "context_bot_db",
    "user": "rolo",
    "password": "EnzoDaniel*2023"
}

# --- CONFIGURACION DE ACTIVOS ---
ACTIVOS = [
    "USDCHF-OTC",
    "USDZAR-OTC",
    "USDTRY-OTC",
    "USDHKD-OTC",
    "AUDCAD-OTC",
    "EURGBP-OTC",
    "GBPUSD-OTC",
    "EURUSD-OTC"
]

# --- CONFIGURACION DE INDICADORES ---
ADX_PERIOD = 14
AO_FAST = 5
AO_SLOW = 34
MIN_VELAS_PARA_INDICADORES = 35  # AO necesita 34 velas + 1 de buffer

# --- ESTRUCTURA PARA ALMACENAR VELAS ---
colores_velas = {activo: [''] * 10 for activo in ACTIVOS}
resultados_patrones = {activo: {} for activo in ACTIVOS}
velas_acumuladas = []
velas_para_calculo = {activo: [] for activo in ACTIVOS}  # Buffer para cálculos
last_candle_time = 0
contador_velas = 0
MAX_CANDLE_RETRIES = 3
RETRY_DELAY_SECONDS = 1

# ============================================
# FUNCIONES DE CÁLCULO DE INDICADORES (Python Puro)
# ============================================

def calcular_adx_manual(high, low, close, period=14):
    """
    Calcula ADX, +DI, -DI sin librerías externas
    Returns: (adx, plus_di, minus_di)
    """
    n = len(high)
    if n < period * 2:
        return None, None, None
    
    plus_dm = [0.0] * n
    minus_dm = [0.0] * n
    tr = [0.0] * n
    
    # Calcular DM y TR
    for i in range(1, n):
        high_diff = high[i] - high[i-1]
        low_diff = low[i-1] - low[i]
        
        if high_diff > low_diff and high_diff > 0:
            plus_dm[i] = high_diff
        if low_diff > high_diff and low_diff > 0:
            minus_dm[i] = low_diff
        
        tr[i] = max(
            high[i] - low[i],
            abs(high[i] - close[i-1]),
            abs(low[i] - close[i-1])
        )
    
    # Suavizado Wilder (14 períodos)
    smoothed_tr = [0.0] * n
    smoothed_plus_dm = [0.0] * n
    smoothed_minus_dm = [0.0] * n

    smoothed_tr[period] = sum(tr[1:period+1])
    smoothed_plus_dm[period] = sum(plus_dm[1:period+1])
    smoothed_minus_dm[period] = sum(minus_dm[1:period+1])
    
    for i in range(period+1, n):
        smoothed_tr[i] = smoothed_tr[i-1] - (smoothed_tr[i-1] / period) + tr[i]
        smoothed_plus_dm[i] = smoothed_plus_dm[i-1] - (smoothed_plus_dm[i-1] / period) + plus_dm[i]
        smoothed_minus_dm[i] = smoothed_minus_dm[i-1] - (smoothed_minus_dm[i-1] / period) + minus_dm[i]
    
    # Calcular +DI y -DI
    plus_di = [0.0] * n
    minus_di = [0.0] * n
    
    for i in range(period, n):
        if smoothed_tr[i] > 0:
            plus_di[i] = (smoothed_plus_dm[i] / smoothed_tr[i]) * 100
            minus_di[i] = (smoothed_minus_dm[i] / smoothed_tr[i]) * 100
    
    # Calcular DX
    dx = [0.0] * n
    for i in range(period, n):
        if (plus_di[i] + minus_di[i]) > 0:
            dx[i] = abs(plus_di[i] - minus_di[i]) / (plus_di[i] + minus_di[i]) * 100
    
    # Calcular ADX (suavizado de DX)
    adx = [0.0] * n
    adx[period * 2] = sum(dx[period:period*2]) / period
    
    for i in range(period*2+1, n):
        adx[i] = (adx[i-1] * (period-1) + dx[i]) / period
    
    return adx[-1], plus_di[-1], minus_di[-1]

def calcular_ao_manual(high, low, fast=5, slow=34):
    """
    Calcula Awesome Oscillator sin librerías externas
    AO = SMA(Median Price, 5) - SMA(Median Price, 34)
    """
    if len(high) < slow:
        return None
    
    median_price = [(high[i] + low[i]) / 2 for i in range(len(high))]
    
    sma_fast = sum(median_price[-fast:]) / fast
    sma_slow = sum(median_price[-slow:]) / slow
    
    return sma_fast - sma_slow

def calcular_indicadores_para_activo(activo):
    """
    Calcula todos los indicadores para un activo usando el buffer de velas
    """
    buffer = velas_para_calculo[activo]
    
    if len(buffer) < MIN_VELAS_PARA_INDICADORES:
        return {'adx': None, 'pos_di': None, 'neg_di': None, 'awesome_oscillator': None}
    
    try:
        high = [v['high'] for v in buffer]
        low = [v['low'] for v in buffer]
        close = [v['close'] for v in buffer]
        
        adx, pos_di, neg_di = calcular_adx_manual(high, low, close, period=ADX_PERIOD)
        ao = calcular_ao_manual(high, low, fast=AO_FAST, slow=AO_SLOW)
        
        # Validar y limitar valores para evitar overflow en PostgreSQL
        return {
            'adx': round(float(adx), 2) if adx is not None and 0 <= adx <= 100 else None,
            'pos_di': round(float(pos_di), 2) if pos_di is not None and 0 <= pos_di <= 100 else None,
            'neg_di': round(float(neg_di), 2) if neg_di is not None and 0 <= neg_di <= 100 else None,
            'awesome_oscillator': round(float(ao), 6) if ao is not None and abs(ao) < 999999 else None
        }
    except Exception as e:
        print(f"Error calculando indicadores para {activo}: {e}")
        return {'adx': None, 'pos_di': None, 'neg_di': None, 'awesome_oscillator': None}

# ============================================
# FUNCIONES DE BASE DE DATOS
# ============================================

def get_db_connection():
    """Establece conexion con la base de datos PostgreSQL"""
    try:
        conn = psycopg2.connect(**DB_CONFIG)
        return conn
    except Exception as e:
        print(f"Error conectando a la base de datos: {e}")
        enviar_telegram_error(f"Error conectando a DB: {str(e)}")
        return None

def limpiar_tabla_velas():
    """
    Borra todos los datos de la tabla velas_activos para empezar fresco
    """
    print("Limpiando tabla de base de datos...")
    conn = get_db_connection()
    if not conn:
        return
    cur = None
    try:
        cur = conn.cursor()
        cur.execute("TRUNCATE TABLE public.velas_activos RESTART IDENTITY;")
        conn.commit()
        print("Tabla limpiada exitosamente.")
    except Exception as e:
        print(f"Error limpiando tabla: {e}")
        enviar_telegram_error(f"Error limpiando tabla: {str(e)}")
        conn.rollback()
    finally:
        if cur:
            cur.close()
        conn.close()

def guardar_velas_acumuladas():
    """
    Guarda todas las velas acumuladas en la tabla velas_activos
    """
    global velas_acumuladas
    if not velas_acumuladas:
        return
    
    conn = get_db_connection()
    if not conn:
        return

    cur = None
    try:
        cur = conn.cursor()

        # Query con columnas originales + nuevas (high, low, indicadores)
        insert_query = """
        INSERT INTO public.velas_activos 
        (activo, start_time, end_time, start_price, end_price, 
         high_price, low_price, adx, pos_di, neg_di, awesome_oscillator, created_at)
        VALUES %s
        """

        execute_values(cur, insert_query, velas_acumuladas)
        conn.commit()
        print(f"Guardadas {len(velas_acumuladas)} velas con indicadores en BD")

        velas_acumuladas = []

    except Exception as e:
        print(f"Error guardando velas en base de datos: {e}")
        enviar_telegram_error(f"Error guardando velas en DB: {str(e)}")
        conn.rollback()
    finally:
        if cur:
            cur.close()
        conn.close()

def enviar_telegram_error(mensaje: str):
    par = "Par: SYSTEM"
    resultado = f"{par}\n{mensaje}"
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
        data = {"chat_id": TELEGRAM_CHAT_ID, "text": resultado}
        requests.post(url, data=data, timeout=10)
    except Exception as e:
        print(f"No se pudo enviar error a Telegram: {e}")

def calculate_seconds_to_next_minute():
    now = datetime.now()
    seconds_current_minute = now.second
    microseconds = now.microsecond / 1_000_000
    seconds_to_next_minute = 60 - seconds_current_minute - microseconds
    return max(0.1, seconds_to_next_minute)

def obtener_candles_con_reintento(activo, periodo, cantidad, tiempo_final, minimo_esperado=1):
    """
    Reintenta la lectura de velas para amortiguar fallos puntuales de conexion.
    """
    ultimo_error = None
    for intento in range(1, MAX_CANDLE_RETRIES + 1):
        try:
            candles = I_want_money.get_candles(activo, periodo, cantidad, tiempo_final)
            if candles and len(candles) >= minimo_esperado:
                return candles

            ultimo_error = (
                f"lectura incompleta para {activo}: "
                f"esperadas >= {minimo_esperado}, recibidas {len(candles) if candles else 0}"
            )
        except Exception as e:
            ultimo_error = str(e)

        print(f"Reintento {intento}/{MAX_CANDLE_RETRIES} fallido para {activo}: {ultimo_error}")
        if intento < MAX_CANDLE_RETRIES:
            time.sleep(RETRY_DELAY_SECONDS)

    return None

def actualizar_buffer_velas(activo, vela):
    """
    Mantiene un buffer de velas para cálculo de indicadores (mínimo 35 velas)
    """
    global velas_para_calculo
    
    velas_para_calculo[activo].append({
        'high': float(vela['max']),
        'low': float(vela['min']),
        'close': float(vela['close'])
    })
    
    # Mantener solo las últimas 40 velas (buffer + margen)
    if len(velas_para_calculo[activo]) > 40:
        velas_para_calculo[activo] = velas_para_calculo[activo][-40:]

def agregar_vela_a_acumuladas(activo, vela_anterior, indicadores):
    """
    Agrega vela con datos OHLC completos + indicadores calculados
    MANTIENE columnas originales: start_price, end_price
    AÑADE: high_price, low_price, indicadores
    """
    global velas_acumuladas
    
    start_time = datetime.fromtimestamp(vela_anterior['from']).time()
    end_time = datetime.fromtimestamp(vela_anterior['to']).time()
    
    # Columnas originales (NO CAMBIAR)
    start_price = float(vela_anterior['open'])
    end_price = float(vela_anterior['close'])
    
    # Nuevas columnas
    high_price = float(vela_anterior['max'])
    low_price = float(vela_anterior['min'])
    
    registro = (
        activo.strip(),
        start_time,
        end_time,
        start_price,
        end_price,
        high_price,
        low_price,
        indicadores['adx'],
        indicadores['pos_di'],
        indicadores['neg_di'],
        indicadores['awesome_oscillator'],
        datetime.now()
    )
    velas_acumuladas.append(registro)

def cargar_historial_inicial():
    """
    Descarga 2.5 horas (150 velas de 1 min) de cada activo y las guarda en BD
    CON CÁLCULO DE INDICADORES
    """
    global last_candle_time, contador_velas, velas_para_calculo
    print("Cargando 2.5 horas de historial (150 velas por activo) con indicadores...")
    cantidad_velas = 150  # 2.5 horas * 60 minutos

    for activo in ACTIVOS:
        try:
            candles = obtener_candles_con_reintento(
                activo, 60, cantidad_velas, time.time(), minimo_esperado=2
            )

            if candles and len(candles) > 1:
                velas_cerradas = candles[:-1]
                vela_en_formacion = candles[-1]

                # Llenar buffer para cálculos con últimas 40 velas
                velas_para_calculo[activo] = []

                # Calcular indicadores para cada vela cerrada
                for vela in velas_cerradas:
                    # Actualizar buffer secuencialmente para evitar duplicados
                    # y usar solo informacion disponible hasta esa vela
                    actualizar_buffer_velas(activo, vela)
                    
                    # Calcular indicadores
                    indicadores = calcular_indicadores_para_activo(activo)
                    
                    # Agregar a acumuladas
                    agregar_vela_a_acumuladas(activo, vela, indicadores)
                    contador_velas += 1

                # Guardamos la vela en formacion solo como referencia
                ultima_vela_time = vela_en_formacion['from']
                if ultima_vela_time > last_candle_time:
                    last_candle_time = ultima_vela_time

                print(f"Historial cargado para {activo} ({len(velas_cerradas)} velas con indicadores)")
            else:
                print(f"No se pudieron obtener suficientes velas historicas para {activo}")

        except Exception as e:
            print(f"Error cargando historial para {activo}: {e}")
            enviar_telegram_error(f"Error cargando historial {activo}: {str(e)}")

    # Guardar todo el historial en BD de una vez
    guardar_velas_acumuladas()
    print(f"Historial completado. Total velas en BD: {contador_velas}")

# ============================================
# INICIALIZACIÓN
# ============================================

I_want_money = IQ_Option(IQ_EMAIL, IQ_PASSWORD)
I_want_money.connect()
print(f"Activos monitoreados: {', '.join(ACTIVOS)}")
print("="*50)

# Probar conexion a BD
test_conn = get_db_connection()
if test_conn:
    print("Conexion a PostgreSQL exitosa")
    test_conn.close()
else:
    print("No se pudo conectar a PostgreSQL. Verifica la configuracion.")
    sys.exit(1)

# 1. Limpiar tabla antes de empezar
limpiar_tabla_velas()

# 2. Cargar historial inicial con indicadores
cargar_historial_inicial()

print("Iniciando monitoreo en vivo con cálculo de indicadores...")
print("="*50)

# ============================================
# CICLO PRINCIPAL
# ============================================

try:
    while True:
        # Verificamos un activo principal para detectar el cambio de minuto
        candles_ref = obtener_candles_con_reintento(
            "EURUSD-OTC", 60, 2, time.time(), minimo_esperado=2
        )
        
        if candles_ref and len(candles_ref) >= 2:
            current_candle = candles_ref[1]
            candle_time = current_candle['from']

            try:
                # Esperar hasta que haya un nuevo minuto cerrado
                if candle_time != last_candle_time:
                    dt_object = datetime.fromtimestamp(candles_ref[0]['from'])
                    minutos = dt_object.minute

                    for activo in ACTIVOS:
                        candles = obtener_candles_con_reintento(
                            activo, 60, 2, time.time(), minimo_esperado=2
                        )
                        
                        if candles and len(candles) >= 2:
                            vela_cerrada = candles[0]
                            
                            # Actualizar buffer de velas para cálculo
                            actualizar_buffer_velas(activo, vela_cerrada)
                            
                            # Calcular indicadores con el buffer actualizado
                            indicadores = calcular_indicadores_para_activo(activo)
                            
                            # Agregar vela con indicadores
                            agregar_vela_a_acumuladas(activo, vela_cerrada, indicadores)
                            contador_velas += 1
                            
                            # Log de indicadores para debugging
                            if any(valor is not None for valor in indicadores.values()):
                                adx_txt = f"{indicadores['adx']:.2f}" if indicadores['adx'] is not None else "None"
                                pos_di_txt = f"{indicadores['pos_di']:.2f}" if indicadores['pos_di'] is not None else "None"
                                neg_di_txt = f"{indicadores['neg_di']:.2f}" if indicadores['neg_di'] is not None else "None"
                                ao_txt = f"{indicadores['awesome_oscillator']:.4f}" if indicadores['awesome_oscillator'] is not None else "None"
                                print(f"{activo} | ADX: {adx_txt} | +DI: {pos_di_txt} | -DI: {neg_di_txt} | AO: {ao_txt}")
                        else:
                            print(f"No se pudieron obtener velas para {activo}")

                    guardar_velas_acumuladas()
                    last_candle_time = candle_time

                    tiempo_espera = calculate_seconds_to_next_minute()
                    if tiempo_espera < 0:
                        tiempo_espera = 0
                    time.sleep(tiempo_espera)
                else:
                    time.sleep(0.1)

            except Exception as e:
                print(f"Error en el loop principal: {e}")
                enviar_telegram_error(f"Error en loop principal: {str(e)}")
                time.sleep(5)
        else:
            print("No se pudo leer la referencia EURUSD-OTC tras los reintentos")
            time.sleep(RETRY_DELAY_SECONDS)
            
except KeyboardInterrupt:
    print("\nDetencion manual detectada...")
except Exception as e:
    print(f"\nError critico: {e}")
    enviar_telegram_error(f"Error critico: {str(e)}")
finally:
    if velas_acumuladas:
        print("\nGuardando velas restantes antes de salir...")
        guardar_velas_acumuladas()
    print(f"Total velas procesadas en esta sesion: {contador_velas}")
    print("Script finalizado.")
