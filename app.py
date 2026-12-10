# -*- coding: utf-8 -*-
import json
import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from functools import wraps

import select
from collections import deque
import board
import adafruit_dht
import bcrypt  # 비밀번호 해싱/검증
import jwt  # JWT (JSON Web Token) 처리
import mysql.connector
import psutil
import redis  # Redis 라이브러리
import requests
import serial
from apscheduler.schedulers.background import BackgroundScheduler
from flask import Flask, jsonify, make_response, request, send_from_directory
from flask_cors import CORS
import logging
from dotenv import load_dotenv

# 비밀 값(SECRET_KEY 등)은 저장소에 없는 .env에서 읽는다. pm2 환경변수가 이미 있으면 그쪽이 우선.
load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

# werkzeug의 요청 로그(INFO, 1초마다 오는 상태 조회 등)가 pm2 error 로그를 채우므로 끈다.
# 경고(WARNING) 이상과 예외 traceback은 그대로 남는다.
logging.getLogger("werkzeug").setLevel(logging.WARNING)

# --- 설정: JWT 및 보안 설정 ---
# 2026-12-07: 예전에는 공개 저장소에 적힌 기본값으로 대체돼 누구나 로그인 토큰을 위조할 수 있었다.
# 이제 .env에 SECRET_KEY가 없으면 서버를 시작하지 않는다.
SECRET_KEY = os.environ.get("SECRET_KEY", "")
if len(SECRET_KEY) < 32:
    sys.exit("SECRET_KEY 환경변수(.env)가 없거나 32자 미만입니다. 서버를 시작하지 않습니다.")
JWT_ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 30
REFRESH_TOKEN_EXPIRE_DAYS = (
    7  # 여기서는 refresh token을 구현하지 않지만, 개념적으로 추가
)

# --- 설정: Redis 설정 ---
REDIS_HOST = "localhost"
REDIS_PORT = 6379
REDIS_DB = 0

# --- 설정: Node.js (dbPool.js) 기준 DB 설정 ---
DB_CONFIG = {
    "host": "127.0.0.1",
    "port": "3306",
    "user": "master",
    "password": "1234",
    "database": "smart_home",
}

# --- 설정: Python (server.py) 기준 하드웨어 설정 ---
SENSOR_PIN = 26
dht_device = adafruit_dht.DHT22(board.D26, use_pulseio=False)
SERIAL_PORT = "/dev/arduino"
BAUD_RATE = 9600

_serial_conn: serial.Serial | None = None
_serial_lock = threading.Lock()

SERVO_PORT = os.environ.get("SERVO_PORT", "/dev/ttyUSB0")  # udev로 고정한 /dev/servo 권장 (.env)
_servo_conn: serial.Serial | None = None
_servo_lock = threading.Lock()


_SERIAL_TIMEOUT = 5  # USB 끊김 시 readline()이 OS 레벨에서 영원히 블로킹되는 것을 방지

def _ensure_arduino_conn() -> None:
    """_serial_lock을 쥔 상태에서 호출. 포트를 열면 아두이노가 리셋되므로 2초 기다린다."""
    global _serial_conn
    if _serial_conn is None or not _serial_conn.is_open:
        _serial_conn = serial.Serial(SERIAL_PORT, BAUD_RATE, timeout=_SERIAL_TIMEOUT)
        time.sleep(2)  # 최초 연결 시 아두이노 리셋 대기
        _serial_conn.reset_input_buffer()  # 리셋 중 쌓인 garbage 제거


def _ensure_servo_conn() -> None:
    """_servo_lock을 쥔 상태에서 호출. CH340 보드도 포트를 열면 리셋된다."""
    global _servo_conn
    if _servo_conn is None or not _servo_conn.is_open:
        _servo_conn = serial.Serial(SERVO_PORT, BAUD_RATE, timeout=_SERIAL_TIMEOUT)
        time.sleep(2)
        _servo_conn.reset_input_buffer()


def _warm_up_serial_ports() -> None:
    """서버 시작 직후 두 아두이노 포트를 미리 열어, 첫 명령에서 리셋 2초를 기다리지 않게 한다."""
    for name, lock, ensure in (("arduino", _serial_lock, _ensure_arduino_conn),
                               ("servo", _servo_lock, _ensure_servo_conn)):
        try:
            with lock:
                ensure()
            print(f"Serial warm-up done: {name}")
        except Exception as e:
            print(f"Serial warm-up failed ({name}): {e}", file=sys.stderr)


def _arduino_cmd(command: str) -> str:
    """Lock으로 동기화된 아두이노 시리얼 통신. 연결이 끊기면 재연결."""
    global _serial_conn
    with _serial_lock:
        try:
            _ensure_arduino_conn()
            _serial_conn.write(f"{command}\n".encode("utf-8"))
            # select()로 하드 타임아웃: USB 연결이 끊겨도 readline()이 블로킹되지 않음
            ready, _, _ = select.select([_serial_conn.fileno()], [], [], _SERIAL_TIMEOUT)
            if not ready:
                _serial_conn.close()
                _serial_conn = None
                raise TimeoutError(f"Arduino not responding to '{command}' within {_SERIAL_TIMEOUT}s")
            raw = _serial_conn.readline()
            try:
                return raw.decode("utf-8").strip()
            except UnicodeDecodeError:
                return raw.decode("latin-1").strip()
        except Exception as e:
            if _serial_conn:
                try:
                    _serial_conn.close()
                except Exception:
                    pass
            _serial_conn = None
            raise e


def _servo_cmd(command: str, drop_if_busy: bool = False) -> bool:
    """서보 아두이노에 시리얼 명령 전송. 응답 없음. 보냈으면 True.

    drop_if_busy=True면 다른 요청이 포트를 쓰는 중(재연결 대기 등)일 때 기다리지 않고 버린다.
    버튼을 누르고 있으면 0.2초마다 명령이 오는데, 밀린 명령이 한꺼번에 실행되는 것을 막는다.
    """
    global _servo_conn
    if not _servo_lock.acquire(blocking=not drop_if_busy):
        return False
    try:
        try:
            _ensure_servo_conn()
            _, writable, _ = select.select([], [_servo_conn.fileno()], [], _SERIAL_TIMEOUT)
            if not writable:
                _servo_conn.close()
                _servo_conn = None
                raise TimeoutError(f"Servo not writable within {_SERIAL_TIMEOUT}s")
            _servo_conn.write(f"{command}\n".encode("utf-8"))
            return True
        except Exception as e:
            if _servo_conn:
                try:
                    _servo_conn.close()
                except Exception:
                    pass
            _servo_conn = None
            raise e
    finally:
        _servo_lock.release()


SERVER_PORT = 5000  # Node.js 서버 포트 기준
DUST_SENSOR_URL = os.environ.get(
    "DUST_SENSOR_URL", "http://192.168.0.38/dust"
)  # Wemos D1 IP로 변경
S20_HOST = os.environ.get("S20_HOST", "192.168.0.13:8282")

# --- 설정: CCTV (mjpg_streamer) ---
CCTV_CONFIG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cctv_config.json")
REBOOT_SCHEDULE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "reboot_schedule.json")
CCTV_SUPPORTED_OPTIONS = [
    {"resolution": "160x120",  "fps": [30]},
    {"resolution": "176x144",  "fps": [30]},
    {"resolution": "320x176",  "fps": [30]},
    {"resolution": "320x240",  "fps": [30]},
    {"resolution": "352x288",  "fps": [30]},
    {"resolution": "432x240",  "fps": [30]},
    {"resolution": "544x288",  "fps": [30]},
    {"resolution": "640x360",  "fps": [30]},
    {"resolution": "640x480",  "fps": [30]},
    {"resolution": "752x416",  "fps": [30]},
    {"resolution": "800x448",  "fps": [30]},
    {"resolution": "800x600",  "fps": [30]},
    {"resolution": "864x480",  "fps": [30]},
    {"resolution": "960x544",  "fps": [30]},
    {"resolution": "960x720",  "fps": [30]},
    {"resolution": "1024x576", "fps": [30]},
    {"resolution": "1184x656", "fps": [30]},
    {"resolution": "1280x720", "fps": [30]},
    {"resolution": "1280x960", "fps": [30]},
]

# --- 설정: 쿠키 및 CORS ---
# 개발 시 React 개발 서버 주소로 설정 (예: http://localhost:5173)
# 프로덕션에서는 Flask가 프론트를 직접 서빙하므로 CORS 불필요하나 일관성을 위해 유지
FRONTEND_ORIGIN = os.environ.get("FRONTEND_ORIGIN", "http://localhost:5173")
# HTTPS 환경이면 환경변수 COOKIE_SECURE=true 로 설정
COOKIE_SECURE = os.environ.get("COOKIE_SECURE", "false").lower() == "true"

# --- 전역 변수 ---
app = Flask(__name__, static_folder="dist")
CORS(
    app,
    resources={r"/api/*": {"origins": FRONTEND_ORIGIN, "supports_credentials": True}},
)
db_pool = None
redis_client = None
scheduler: BackgroundScheduler | None = None


# --- 6. 인증/인가 헬퍼 함수 및 데코레이터 ---
def format_rows_datetime(rows):
    """DB에서 가져온 row의 datetime 필드에 KST(+09:00) 정보를 붙여 반환"""
    result = []
    for row in rows:
        formatted = {}
        for k, v in row.items():
            if isinstance(v, datetime):
                formatted[k] = v.strftime("%Y-%m-%dT%H:%M:%S+09:00")
            else:
                formatted[k] = v
        result.append(formatted)
    return result


def get_db_connection():
    """DB 풀에서 커넥션을 가져오고, 연결 실패 시 500 에러를 발생시킵니다."""
    try:
        return db_pool.get_connection()
    except mysql.connector.Error as e:
        print(f"DB connection error: {e}", file=sys.stderr)
        return None


# --- DB 헬퍼 함수 ---
def _db_fetchone(query: str, params=None) -> dict | None:
    conn = db_pool.get_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute(query, params or ())
        return cursor.fetchone()
    finally:
        cursor.close()
        conn.close()


def _db_fetchall(query: str, params=None) -> list:
    conn = db_pool.get_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute(query, params or ())
        return cursor.fetchall()
    finally:
        cursor.close()
        conn.close()


def _db_insert(query: str, params=None) -> int:
    """INSERT 실행 후 lastrowid 반환"""
    conn = db_pool.get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(query, params or ())
        conn.commit()
        return cursor.lastrowid
    finally:
        cursor.close()
        conn.close()


def _db_execute(query: str, params=None) -> int:
    """UPDATE/DELETE 실행 후 rowcount 반환"""
    conn = db_pool.get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(query, params or ())
        conn.commit()
        return cursor.rowcount
    finally:
        cursor.close()
        conn.close()


def _record_history(command: str, response: str) -> None:
    try:
        _db_insert(
            "INSERT INTO history (command, response, timestamp) VALUES (%s, %s, NOW())",
            (command, response),
        )
    except mysql.connector.Error as e:
        print(f"DB error saving history: {e}", file=sys.stderr)


def login_required(f):
    """JWT 토큰을 검증하고 사용자 ID를 요청 객체에 저장하는 데코레이터"""

    @wraps(f)
    def decorated_function(*args, **kwargs):
        token = None
        # Authorization: Bearer <token> 헤더에서 토큰 추출
        auth_header = request.headers.get("Authorization")
        if auth_header and auth_header.startswith("Bearer "):
            token = auth_header.split(" ")[1]

        # 헤더에 없으면 쿠키에서 확인 (Nginx auth_request 및 <img> 태그용)
        if not token:
            token = request.cookies.get("access_token_cookie")

        if not token:
            return jsonify({"message": "Token is missing from header or cookie."}), 401

        try:
            # 토큰 디코딩 및 검증
            payload = jwt.decode(token, SECRET_KEY, algorithms=[JWT_ALGORITHM])
            request.user_id = payload.get("user_id")  # 사용자 ID를 요청 객체에 저장
        except jwt.ExpiredSignatureError:
            return jsonify({"message": "Token has expired."}), 401
        except jwt.InvalidTokenError:
            return jsonify({"message": "Invalid token."}), 401

        return f(*args, **kwargs)

    return decorated_function


# JWT 생성 함수
def create_access_token(user_id: int):
    """Access Token 생성 (30분 만료)"""
    expire = datetime.now(timezone.utc) + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    to_encode = {"user_id": user_id, "exp": expire}
    return jwt.encode(to_encode, SECRET_KEY, algorithm=JWT_ALGORITHM)


def create_refresh_token(user_id: int):
    """Refresh Token 생성 및 Redis에 저장 (7일 만료)"""
    # UUID를 사용하여 고유한 Refresh Token 값 생성
    import uuid

    token_value = str(uuid.uuid4())

    # Refresh Token 만료 시간
    expires_in_seconds = int(timedelta(days=REFRESH_TOKEN_EXPIRE_DAYS).total_seconds())

    # Redis에 토큰 값(Key)과 사용자 ID(Value)를 저장하고 만료 시간 설정
    redis_key = f"refresh:{token_value}"
    redis_client.set(redis_key, user_id, ex=expires_in_seconds)

    return token_value


def set_token_cookies(response, access_token, refresh_token):
    """응답 객체에 access/refresh 토큰을 HttpOnly 쿠키로 설정"""
    response.set_cookie(
        "access_token_cookie",
        access_token,
        httponly=True,
        secure=COOKIE_SECURE,
        samesite="Strict",
        max_age=ACCESS_TOKEN_EXPIRE_MINUTES * 60,
    )
    response.set_cookie(
        "refresh_token_cookie",
        refresh_token,
        httponly=True,
        secure=COOKIE_SECURE,
        samesite="Strict",
        max_age=int(timedelta(days=REFRESH_TOKEN_EXPIRE_DAYS).total_seconds()),
    )
    return response


def clear_token_cookies(response):
    """응답 객체에서 토큰 쿠키 삭제"""
    response.delete_cookie("access_token_cookie")
    response.delete_cookie("refresh_token_cookie")
    return response


# --- 1. 하드웨어 제어 함수 ---
def send_command_to_arduino(command):
    """아두이노로 명령을 전송하고 응답을 DB에 기록한 뒤 반환합니다."""
    try:
        response = _arduino_cmd(command)
        print(f"Arduino command: {command}, response: {response}")
    except Exception as e:
        print(f"Serial Error: {e}", file=sys.stderr)
        return {"status": "error", "message": f"Error communicating with Arduino: {e}"}

    _record_history(command, response)
    return {"status": "success", "message": "Command sent to Arduino.", "arduinoResponse": response}


# --- 2. 백그라운드 센서 데이터 저장 ---
# DHT22는 2초에 한 번만 읽을 수 있고 자주 실패한다. 요청마다 직접 읽으면 실패 시 응답이 10초까지 걸리고
# 여러 요청이 겹치면 서로 충돌하므로, 백그라운드 스레드 한 곳에서만 읽고 마지막 성공 값을 캐시한다.
_dht_lock = threading.Lock()
_dht_cache = {"temperature": None, "humidity": None, "ts": 0.0}
_DHT_POLL_SEC = 3
_DHT_MAX_AGE_SEC = 60  # 이보다 오래된 값은 센서 고장으로 보고 돌려주지 않는다


def _read_dht_once() -> bool:
    with _dht_lock:
        try:
            temperature = dht_device.temperature
            humidity = dht_device.humidity
        except RuntimeError:
            return False
    if temperature is None or humidity is None:
        return False
    _dht_cache.update(temperature=round(temperature, 1), humidity=round(humidity, 1), ts=time.time())
    return True


def _dht_poll_loop() -> None:
    while True:
        _read_dht_once()
        time.sleep(_DHT_POLL_SEC)


def _get_dht_cached() -> tuple[float | None, float | None]:
    if time.time() - _dht_cache["ts"] <= _DHT_MAX_AGE_SEC:
        return _dht_cache["temperature"], _dht_cache["humidity"]
    return None, None


def read_and_save_dht_data_task():
    """5분마다 온습도 센서 데이터를 원격 DB에 저장하는 백그라운드 작업 (캐시 값 사용)"""
    temperature, humidity = _get_dht_cached()
    try:
        if humidity is not None and temperature is not None:
            _db_insert(
                "INSERT INTO sensor_data (temperature, humidity, timestamp) VALUES (%s, %s, NOW())",
                (temperature, humidity),
            )
            print(f"Background sensor data saved: Temp={temperature}°C, Humidity={humidity}%")
        else:
            print("Background sensor read failed. Retrying...")
    except Exception as e:
        print(f"Background sensor read error: {e}", file=sys.stderr)

    _schedule_next_5min(read_and_save_dht_data_task)


def _schedule_next_5min(task_fn):
    """다음 5분 정각(:00, :05, :10, ...)까지 남은 시간을 계산해 task_fn을 예약"""
    now = datetime.now()
    next_minute = (now.minute // 5 + 1) * 5
    if next_minute >= 60:
        next_run = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    else:
        next_run = now.replace(minute=next_minute, second=0, microsecond=0)
    delay = (next_run - datetime.now()).total_seconds()
    t = threading.Timer(delay, task_fn)
    t.daemon = True
    t.start()


def read_and_save_dust_data_task():
    """5분 정각마다 Wemos D1의 /dust 엔드포인트를 GET해서 dust_data 테이블에 저장"""
    try:
        resp = requests.get(DUST_SENSOR_URL, timeout=5)
        resp.raise_for_status()
        data = resp.json()
        if data.get("status") != "success":
            print(f"Dust sensor returned error: {data}", file=sys.stderr)
        else:
            _db_insert(
                "INSERT INTO dust_data (pm1_0, pm2_5, pm10, timestamp) VALUES (%s, %s, %s, NOW())",
                (data["pm1_0"], data["pm2_5"], data["pm10"]),
            )
            print(f"Dust data saved: PM1.0={data['pm1_0']} PM2.5={data['pm2_5']} PM10={data['pm10']}")
    except requests.RequestException as e:
        print(f"Dust sensor fetch error: {e}", file=sys.stderr)
    except Exception as e:
        print(f"Unexpected error in dust task: {e}", file=sys.stderr)

    _schedule_next_5min(read_and_save_dust_data_task)


# --- 3. API 엔드포인트 정의 ---
@app.route("/api/arduino/send-command", methods=["POST"])
@login_required
def handle_send_command():
    """React 앱에서 명령을 받아 아두이노로 전송하고 DB에 기록"""
    global db_pool
    data = request.get_json()
    command_to_send = data.get("command")

    if not command_to_send:
        return jsonify(
            {"status": "error", "message": "The 'command' field is required."}
        ), 400

    print(f"Received command from Client: {command_to_send}")

    result = send_command_to_arduino(command_to_send)
    return jsonify(result), 200 if result["status"] == "success" else 500


@app.route("/api/arduino/dht-sensor", methods=["GET"])
@login_required
def handle_get_sensor_data():
    """실시간 온습도 데이터 반환 (백그라운드에서 3초마다 읽은 최신 값)"""
    temperature, humidity = _get_dht_cached()
    if humidity is not None and temperature is not None:
        return jsonify({"temperature": temperature, "humidity": humidity, "status": "success"})
    print(f"Sensor read error on /dht-sensor: no DHT22 reading in last {_DHT_MAX_AGE_SEC}s", file=sys.stderr)
    return jsonify({"status": "error", "message": "Failed to retrieve data from sensor."}), 500


@app.route("/api/arduino/dht-history", methods=["GET"])
@login_required
def handle_get_dht_history():
    """원격 DB에서 온습도 히스토리 조회 (페이지네이션)"""
    try:
        page = int(request.args.get("page", 1))
        limit = int(request.args.get("limit", 10))
        offset = (page - 1) * limit
        rows = format_rows_datetime(_db_fetchall(
            "SELECT * FROM sensor_data ORDER BY id DESC LIMIT %s OFFSET %s", (limit, offset)
        ))
        total = _db_fetchone("SELECT COUNT(*) AS count FROM sensor_data")["count"]
        return jsonify({"status": "success", "data": rows, "total": total, "page": page, "limit": limit}), 200
    except mysql.connector.Error as e:
        print(f"Database error on /dht-history: {e}", file=sys.stderr)
        return jsonify({"status": "error", "message": "Failed to fetch sensor data."}), 500
    except Exception as e:
        print(f"Error on /dht-history: {e}", file=sys.stderr)
        return jsonify({"status": "error", "message": "Internal server error."}), 500


@app.route("/api/arduino/dht-history/today", methods=["GET"])
@login_required
def handle_get_dht_history_today():
    """오늘 날짜(로컬 시간 기준) 온습도 기록 전체 조회 — timestamp ASC"""
    try:
        rows = format_rows_datetime(_db_fetchall(
            "SELECT * FROM sensor_data WHERE DATE(timestamp) = %s ORDER BY timestamp ASC",
            (datetime.now().date(),),
        ))
        return jsonify({"status": "success", "data": rows}), 200
    except Exception as e:
        print(f"Error on /dht-history/today: {e}", file=sys.stderr)
        return jsonify({"status": "error", "message": "Internal server error."}), 500


@app.route("/api/arduino/aircon-history", methods=["GET"])
@login_required
def handle_get_aircon_history():
    """원격 DB에서 에어컨 제어 히스토리 조회 (페이지네이션)"""
    try:
        page = int(request.args.get("page", 1))
        limit = int(request.args.get("limit", 10))
        offset = (page - 1) * limit
        rows = format_rows_datetime(_db_fetchall(
            "SELECT * FROM history ORDER BY id DESC LIMIT %s OFFSET %s", (limit, offset)
        ))
        total = _db_fetchone("SELECT COUNT(*) AS count FROM history")["count"]
        return jsonify({"status": "success", "data": rows, "total": total, "page": page, "limit": limit}), 200
    except mysql.connector.Error as e:
        print(f"Database error on /aircon-history: {e}", file=sys.stderr)
        return jsonify({"status": "error", "message": "Failed to fetch aircon history."}), 500
    except Exception as e:
        print(f"Error on /aircon-history: {e}", file=sys.stderr)
        return jsonify({"status": "error", "message": "Internal server error."}), 500


def _seek_page(table, timestamp_str, limit):
    """주어진 timestamp에 가장 가까운 레코드가 속한 페이지 번호를 반환하는 내부 헬퍼"""
    try:
        ts = datetime.fromisoformat(timestamp_str.replace("Z", "+00:00"))
        ts_kst = ts.astimezone(timezone(timedelta(hours=9))).replace(tzinfo=None)
    except ValueError:
        return None, "Invalid timestamp format. Use ISO 8601."
    try:
        # DESC 정렬 기준: target_ts보다 최신인 레코드 수 = offset
        row = _db_fetchone(f"SELECT COUNT(*) AS cnt FROM {table} WHERE timestamp > %s", (ts_kst,))
        page = (row["cnt"] // limit) + 1
        return page, None
    except mysql.connector.Error as e:
        return None, str(e)


@app.route("/api/arduino/dht-history/seek", methods=["GET"])
@login_required
def handle_dht_history_seek():
    """주어진 timestamp가 속한 온습도 이력 페이지 번호 반환"""
    timestamp_str = request.args.get("timestamp")
    limit = int(request.args.get("limit", 10))

    if not timestamp_str:
        return jsonify({"status": "error", "message": "timestamp is required."}), 400

    page, err = _seek_page("sensor_data", timestamp_str, limit)
    if err:
        return jsonify({"status": "error", "message": err}), 400
    return jsonify({"status": "success", "page": page}), 200


@app.route("/api/arduino/aircon-history/seek", methods=["GET"])
@login_required
def handle_aircon_history_seek():
    """주어진 timestamp가 속한 에어컨 제어 이력 페이지 번호 반환"""
    timestamp_str = request.args.get("timestamp")
    limit = int(request.args.get("limit", 10))

    if not timestamp_str:
        return jsonify({"status": "error", "message": "timestamp is required."}), 400

    page, err = _seek_page("history", timestamp_str, limit)
    if err:
        return jsonify({"status": "error", "message": err}), 400
    return jsonify({"status": "success", "page": page}), 200


@app.route("/api/arduino/dust-history", methods=["GET"])
@login_required
def handle_get_dust_history():
    """미세먼지 이력 조회 (페이지네이션 or from/to 범위 조회)"""
    try:
        from_str = request.args.get("from")
        to_str   = request.args.get("to")
        if from_str and to_str:
            kst = timezone(timedelta(hours=9))
            from_kst = datetime.fromisoformat(from_str.replace("Z", "+00:00")).astimezone(kst).replace(tzinfo=None)
            to_kst   = datetime.fromisoformat(to_str.replace("Z", "+00:00")).astimezone(kst).replace(tzinfo=None)
            rows = format_rows_datetime(_db_fetchall(
                "SELECT * FROM dust_data WHERE timestamp >= %s AND timestamp <= %s ORDER BY timestamp ASC",
                (from_kst, to_kst),
            ))
            return jsonify({"status": "success", "data": rows}), 200

        page   = int(request.args.get("page", 1))
        limit  = int(request.args.get("limit", 10))
        offset = (page - 1) * limit
        rows  = format_rows_datetime(_db_fetchall(
            "SELECT * FROM dust_data ORDER BY id DESC LIMIT %s OFFSET %s", (limit, offset)
        ))
        total = _db_fetchone("SELECT COUNT(*) AS count FROM dust_data")["count"]
        return jsonify({"status": "success", "data": rows, "total": total, "page": page, "limit": limit}), 200
    except mysql.connector.Error as e:
        print(f"DB error on /dust-history: {e}", file=sys.stderr)
        return jsonify({"status": "error", "message": "Failed to fetch dust history."}), 500
    except Exception as e:
        print(f"Error on /dust-history: {e}", file=sys.stderr)
        return jsonify({"status": "error", "message": "Internal server error."}), 500


@app.route("/api/arduino/dust-history/today", methods=["GET"])
@login_required
def handle_get_dust_history_today():
    """오늘 날짜(로컬 시간 기준) 미세먼지 기록 전체 조회 — timestamp ASC"""
    try:
        rows = format_rows_datetime(_db_fetchall(
            "SELECT * FROM dust_data WHERE DATE(timestamp) = %s ORDER BY timestamp ASC",
            (datetime.now().date(),),
        ))
        return jsonify({"status": "success", "data": rows}), 200
    except Exception as e:
        print(f"Error on /dust-history/today: {e}", file=sys.stderr)
        return jsonify({"status": "error", "message": "Internal server error."}), 500



@app.route("/api/arduino/dust-sensor", methods=["GET"])
@login_required
def handle_get_dust_sensor():
    """DB에서 최신 미세먼지 데이터 조회"""
    try:
        row = _db_fetchone("SELECT * FROM dust_data ORDER BY id DESC LIMIT 1")
        if not row:
            return jsonify({"status": "error", "message": "No dust data yet."}), 503
        return jsonify({"status": "success", "data": format_rows_datetime([row])[0]}), 200
    except mysql.connector.Error as e:
        print(f"DB error on /dust-sensor: {e}", file=sys.stderr)
        return jsonify({"status": "error", "message": "Database error."}), 500


LIGHT_SENSOR_THRESHOLD = 20
_light_history: list[bool] = []  # 최근 판정 이력 (히스테리시스용)
_LIGHT_HISTORY_SIZE = 5          # 이력 유지 개수
_LIGHT_ON_VOTES = 3              # ON 판정에 필요한 최소 과반수

def _read_aircon_light() -> dict:
    """빛센서 값을 읽어 ON/OFF 반환. 히스테리시스로 spike 노이즈 억제."""
    global _light_history
    raw = _arduino_cmd("LIGHT")
    try:
        value = int(raw)
    except ValueError:
        print(f"LIGHT raw value parse error: {repr(raw)}", file=sys.stderr)
        raise ValueError(f"LIGHT 응답 파싱 실패: {repr(raw)}")
    current = value >= LIGHT_SENSOR_THRESHOLD
    _light_history.append(current)
    _light_values.append(value)
    if len(_light_history) > _LIGHT_HISTORY_SIZE:
        _light_history = _light_history[-_LIGHT_HISTORY_SIZE:]
    is_on = _light_history.count(True) >= _LIGHT_ON_VOTES
    result = {"is_on": is_on, "light_value": value, "threshold": LIGHT_SENSOR_THRESHOLD,
              "recent_values": list(_light_values)}
    _light_state.update(result=result, ts=time.time())
    return result


# 요청마다 아두이노를 읽지 않고, 백그라운드에서 0.5초마다 읽은 최근 5개(약 2.5초) 기록으로 답한다.
# 프론트가 0.5초 간격으로 5번 묻던 것을 요청 1번으로 줄이고, 탭이 여러 개여도 시리얼 부하가 늘지 않는다.
_LIGHT_POLL_SEC = 0.5
_LIGHT_MAX_AGE_SEC = 5
_light_values: deque = deque(maxlen=_LIGHT_HISTORY_SIZE)
_light_state: dict = {"result": None, "ts": 0.0}


def _aircon_light_poll_loop() -> None:
    last_error = None
    while True:
        try:
            _read_aircon_light()
            if last_error:
                print("Aircon light polling recovered", file=sys.stderr)
            last_error = None
        except Exception as e:
            if str(e) != last_error:  # 같은 오류를 0.5초마다 찍지 않는다
                print(f"Aircon light polling error: {e}", file=sys.stderr)
            last_error = str(e)
        time.sleep(_LIGHT_POLL_SEC)


def _get_aircon_status() -> dict:
    if _light_state["result"] and time.time() - _light_state["ts"] <= _LIGHT_MAX_AGE_SEC:
        return _light_state["result"]
    return _read_aircon_light()  # 폴링이 멈춘 경우에만 직접 읽는다


@app.route("/api/arduino/aircon-status", methods=["GET"])
@login_required
def handle_aircon_status():
    """TENT6000 빛센서로 에어컨 켜짐 여부 실시간 판별"""
    try:
        data = _get_aircon_status()
        return jsonify({"status": "success", **data}), 200
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@app.route("/api/internal/aircon-status", methods=["GET"])
def handle_internal_aircon_status():
    """chatbot.py 전용 — 인증 없이 localhost에서만 접근 가능"""
    if request.remote_addr != "127.0.0.1":
        return jsonify({"error": "forbidden"}), 403
    try:
        return jsonify(_get_aircon_status()), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/internal/arduino/send", methods=["POST"])
def handle_internal_arduino_send():
    """chatbot.py 전용 — 인증 없이 localhost에서만 접근 가능"""
    if request.remote_addr != "127.0.0.1":
        return jsonify({"error": "forbidden"}), 403
    body = request.get_json(silent=True) or {}
    command = body.get("command", "").strip()
    if not command:
        return jsonify({"error": "command required"}), 400
    result = send_command_to_arduino(command)
    return jsonify(result), 200 if result["status"] == "success" else 500


@app.route("/api/internal/torch", methods=["POST"])
def handle_internal_torch():
    """chatbot.py 전용 — 인증 없이 localhost에서만 접근 가능"""
    if request.remote_addr != "127.0.0.1":
        return jsonify({"error": "forbidden"}), 403
    body = request.get_json(silent=True) or {}
    action = body.get("action", "")
    if action not in ("on", "off"):
        return jsonify({"error": "invalid action"}), 400
    try:
        res = requests.post(f"http://{S20_HOST}/torch/{action}", timeout=3)
        return jsonify({"torch": action, "ok": res.status_code == 200})
    except Exception as e:
        return jsonify({"error": str(e)}), 502


@app.route("/api/internal/servo/move", methods=["POST"])
def handle_internal_servo_move():
    """chatbot.py 전용 — 인증 없이 localhost에서만 접근 가능"""
    if request.remote_addr != "127.0.0.1":
        return jsonify({"error": "forbidden"}), 403
    body = request.get_json(silent=True) or {}
    direction = body.get("direction", "")
    if direction not in ("left", "right", "up", "down"):
        return jsonify({"error": "invalid direction"}), 400
    hw_direction = {"up": "down", "down": "up"}.get(direction, direction)
    try:
        _servo_cmd(f"MOVE {hw_direction}")
        return jsonify({"success": True, "direction": direction})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/arduino/environment-history", methods=["GET"])
@login_required
def handle_environment_history():
    """온습도(sensor_data) + 미세먼지(dust_data)를 5분 버킷 기준 JOIN하여 반환 (페이지네이션)"""
    try:
        page = int(request.args.get("page", 1))
        limit = int(request.args.get("limit", 10))
        offset = (page - 1) * limit
        rows = format_rows_datetime(_db_fetchall("""
            SELECT
              FROM_UNIXTIME(FLOOR(UNIX_TIMESTAMP(timestamp) / 300) * 300) AS timestamp,
              MAX(temperature) AS temperature,
              MAX(humidity)    AS humidity,
              MAX(pm1_0)       AS pm1_0,
              MAX(pm2_5)       AS pm2_5,
              MAX(pm10)        AS pm10
            FROM (
              SELECT timestamp, temperature, humidity,
                     NULL AS pm1_0, NULL AS pm2_5, NULL AS pm10
              FROM sensor_data
              UNION ALL
              SELECT timestamp, NULL AS temperature, NULL AS humidity,
                     pm1_0, pm2_5, pm10
              FROM dust_data
            ) combined
            GROUP BY FLOOR(UNIX_TIMESTAMP(timestamp) / 300)
            ORDER BY timestamp DESC
            LIMIT %s OFFSET %s
        """, (limit, offset)))
        total = _db_fetchone("""
            SELECT COUNT(*) AS count FROM (
              SELECT DISTINCT FLOOR(UNIX_TIMESTAMP(timestamp) / 300) AS bucket
              FROM (
                SELECT timestamp FROM sensor_data
                UNION ALL
                SELECT timestamp FROM dust_data
              ) all_ts
            ) cnt
        """)["count"]
        return jsonify({"status": "success", "data": rows, "total": total, "page": page, "limit": limit}), 200
    except mysql.connector.Error as e:
        print(f"DB error on /environment-history: {e}", file=sys.stderr)
        return jsonify({"status": "error", "message": "Failed to fetch environment history."}), 500
    except Exception as e:
        print(f"Error on /environment-history: {e}", file=sys.stderr)
        return jsonify({"status": "error", "message": "Internal server error."}), 500



# --- 서보 모터 ---
@app.route("/api/servo/move", methods=["POST"])
@login_required
def servo_move():
    data = request.get_json()
    direction = (data or {}).get("direction", "")
    if direction not in ("left", "right", "up", "down"):
        return jsonify({"error": "Invalid direction. Must be left, right, up, or down."}), 400
    hw_direction = {"up": "down", "down": "up"}.get(direction, direction)
    try:
        sent = _servo_cmd(f"MOVE {hw_direction}", drop_if_busy=True)
        return jsonify({"success": True, "direction": direction, "skipped": not sent})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# --- 4. React 정적 파일 서빙 ---
@app.route("/", defaults={"path": ""})
@app.route("/<path:path>")
def serve_react_app(path):
    """
    React 앱의 정적 파일 및 클라이언트 사이드 라우팅 처리
    API 경로가 아니면 모두 React 앱으로 연결
    """
    # API 경로는 Flask가 위에서 먼저 처리함

    # 요청된 경로(path)가 'build' 폴더 내에 실제로 존재하는 파일인지 확인
    # (예: /static/js/main.js, /manifest.json)
    if path != "" and os.path.exists(os.path.join(app.static_folder, path)):
        return send_from_directory(app.static_folder, path)
    else:
        # 존재하지 않는 경로(React 라우터가 처리할 /dashboard 등)는
        # 모두 index.html을 반환
        return send_from_directory(app.static_folder, "index.html")


# --- 7. 사용자 인증/인가 API 엔드포인트 ---
@app.route("/api/auth/register", methods=["POST"])
def register():
    """회원가입: 사용자 이름, 비밀번호를 받아 해싱 후 DB에 저장"""
    data = request.get_json(silent=True) or {}
    username = data.get("username")
    password = data.get("password")
    if not username or not password:
        return jsonify({"status": "error", "message": "Username and password are required."}), 400
    hashed_password = bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")
    try:
        if _db_fetchone("SELECT id FROM users WHERE username = %s", (username,)):
            return jsonify({"status": "error", "message": "Username already exists."}), 409
        _db_insert("INSERT INTO users (username, password_hash) VALUES (%s, %s)", (username, hashed_password))
        return jsonify({"status": "success", "message": "User registered successfully."}), 201
    except mysql.connector.Error as e:
        print(f"DB error on /register: {e}", file=sys.stderr)
        return jsonify({"status": "error", "message": "Database error during registration."}), 500


@app.route("/api/auth/login", methods=["POST"])
def login():
    """로그인: 사용자 이름, 비밀번호 검증 후 Access Token 및 Refresh Token 발급"""
    data = request.get_json(silent=True) or {}
    username = data.get("username")
    password = data.get("password")
    try:
        user = _db_fetchone(
            "SELECT id, password_hash, is_active FROM users WHERE username = %s", (username,)
        )
        if user and bcrypt.checkpw(password.encode("utf-8"), user["password_hash"].encode("utf-8")):
            if not user.get("is_active"):
                return jsonify({"status": "error", "message": "Account is inactive. Please contact the administrator."}), 401
            response = make_response(
                jsonify({"status": "success", "message": "Login successful.", "expires_in_minutes": ACCESS_TOKEN_EXPIRE_MINUTES}),
                200,
            )
            return set_token_cookies(response, create_access_token(user["id"]), create_refresh_token(user["id"]))
        return jsonify({"status": "error", "message": "Invalid username or password."}), 401
    except mysql.connector.Error as e:
        print(f"DB error on /login: {e}", file=sys.stderr)
        return jsonify({"status": "error", "message": "Database error during login."}), 500


@app.route("/api/auth/refresh", methods=["POST"])
def refresh_token():
    """Refresh Token 쿠키로 새 Access/Refresh Token 발급 (토큰 로테이션)"""
    old_refresh_token = request.cookies.get("refresh_token_cookie")

    if not old_refresh_token:
        return jsonify({"message": "Refresh token is missing."}), 400

    redis_key = f"refresh:{old_refresh_token}"

    # 1. Redis에서 Refresh Token 확인
    user_id_bytes = redis_client.get(redis_key)

    if not user_id_bytes:
        return jsonify({"message": "Invalid or expired refresh token."}), 401

    try:
        user_id = int(user_id_bytes.decode("utf-8"))
    except ValueError:
        return jsonify({"message": "Invalid user ID stored in token."}), 500

    # 2. 토큰 사용 완료 및 무효화 (Redis에서 삭제)
    redis_client.delete(redis_key)

    # 3. 새 Access Token 및 새 Refresh Token 발급 후 쿠키로 반환
    new_access_token = create_access_token(user_id=user_id)
    new_refresh_token = create_refresh_token(user_id=user_id)

    response = make_response(
        jsonify(
            {
                "status": "success",
                "message": "Tokens refreshed successfully.",
                "expires_in_minutes": ACCESS_TOKEN_EXPIRE_MINUTES,
            }
        ),
        200,
    )
    return set_token_cookies(response, new_access_token, new_refresh_token)


@app.route("/api/user/profile", methods=["GET"])
@login_required
def get_user_profile():
    """회원정보 조회: 로그인된 사용자의 정보 반환"""
    try:
        user = _db_fetchone("SELECT id, username FROM users WHERE id = %s", (request.user_id,))
        if not user:
            return jsonify({"status": "error", "message": "User not found."}), 404
        return jsonify({"status": "success", "user": user}), 200
    except mysql.connector.Error as e:
        print(f"DB error on /profile: {e}", file=sys.stderr)
        return jsonify({"status": "error", "message": "Database error."}), 500


@app.route("/api/user/update-password", methods=["PUT"])
@login_required
def update_password():
    """회원정보 수정 (비밀번호): 로그인된 사용자의 비밀번호 변경"""
    data = request.get_json(silent=True) or {}
    new_password = data.get("new_password")
    if not new_password:
        return jsonify({"status": "error", "message": "New password is required."}), 400
    hashed_password = bcrypt.hashpw(new_password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")
    try:
        affected = _db_execute(
            "UPDATE users SET password_hash = %s WHERE id = %s", (hashed_password, request.user_id)
        )
        if affected == 0:
            return jsonify({"status": "error", "message": "User not found or password unchanged."}), 404
        return jsonify({"status": "success", "message": "Password updated successfully."}), 200
    except mysql.connector.Error as e:
        print(f"DB error on /update-password: {e}", file=sys.stderr)
        return jsonify({"status": "error", "message": "Database error during update."}), 500


@app.route("/api/user/delete", methods=["DELETE"])
@login_required
def delete_user():
    """회원탈퇴: 로그인된 사용자 계정 삭제"""
    try:
        affected = _db_execute("DELETE FROM users WHERE id = %s", (request.user_id,))
        if affected == 0:
            return jsonify({"status": "error", "message": "User not found."}), 404
        return jsonify({"status": "success", "message": "Account deleted successfully."}), 200
    except mysql.connector.Error as e:
        print(f"DB error on /delete-user: {e}", file=sys.stderr)
        return jsonify({"status": "error", "message": "Database error during deletion."}), 500


@app.route("/api/auth/logout", methods=["POST"])
def logout():
    """로그아웃: 쿠키의 Refresh Token을 Redis에서 무효화하고 쿠키 삭제"""
    refresh_token = request.cookies.get("refresh_token_cookie")

    if refresh_token:
        redis_key = f"refresh:{refresh_token}"
        redis_client.delete(redis_key)

    response = make_response(
        jsonify(
            {
                "status": "success",
                "message": "Logout successful. Refresh token invalidated.",
            }
        ),
        200,
    )
    return clear_token_cookies(response)


def get_ssd_temp(device_name="sda"):
    """smartctl을 사용해 SSD 온도를 가져옵니다."""
    try:
        # 'sudo smartctl'이 비밀번호 없이 실행 가능해야 합니다.
        # (필요시 'sudo visudo'로 'kam ALL=(ALL) NOPASSWD: /usr/sbin/smartctl' 추가)
        output = subprocess.check_output(
            ["sudo", "smartctl", "-A", f"/dev/{device_name}"], stderr=subprocess.STDOUT
        ).decode("utf-8")

        # 'Temperature:' 라인에서 숫자 추출
        match = re.search(r"Temperature:\s*(\d+)\s*C", output, re.IGNORECASE)
        if match:
            return f"{match.group(1)}C"

        # NVMe 장치를 위한 대체 검색
        match_nvme = re.search(
            r"Temperature Sensor \d+:\s*(\d+)\s*C", output, re.IGNORECASE
        )
        if match_nvme:
            return f"{match_nvme.group(1)}C"

        return "N/A (Extract Fail)"
    except Exception as e:
        print(f"Smartctl error: {e}", file=sys.stderr)
        return "N/A (smartctl error)"


_io_prev: dict = {}
_io_prev_lock = threading.Lock()


def _io_rates_mb_per_sec() -> tuple[float, float, float, float]:
    now, disk, net = time.monotonic(), psutil.disk_io_counters(), psutil.net_io_counters()
    with _io_prev_lock:
        prev = dict(_io_prev)
        _io_prev.update(t=now, disk=disk, net=net)
    if not prev or now - prev["t"] <= 0:
        return 0.0, 0.0, 0.0, 0.0
    mb = 1024 * 1024 * (now - prev["t"])
    return (
        (disk.read_bytes - prev["disk"].read_bytes) / mb,
        (disk.write_bytes - prev["disk"].write_bytes) / mb,
        (net.bytes_recv - prev["net"].bytes_recv) / mb,
        (net.bytes_sent - prev["net"].bytes_sent) / mb,
    )


@app.route("/api/system/stats", methods=["GET"])
@login_required
def get_system_stats():
    """실시간 시스템 하드웨어 상태를 반환합니다."""
    try:
        # --- 쉘 스크립트의 로직을 Python으로 구현 ---

        # 1. CPU 온도 (vcgencmd)
        temp_str = subprocess.check_output(["vcgencmd", "measure_temp"]).decode("utf-8")
        cpu_temp = temp_str.split("=")[1].split("'")[0]

        # 2. CPU 사용률: 직전 호출 이후 평균 (1초 블로킹 없음, 서버 시작 시 한 번 초기화)
        cpu_usage = psutil.cpu_percent(interval=None)

        # 3. 메모리 사용량 (psutil)
        mem = psutil.virtual_memory()
        mem_total_mb = mem.total / (1024 * 1024)
        # 'available'은 'free'보다 더 정확한 실제 사용 가능 메모리입니다.
        mem_avail_mb = mem.available / (1024 * 1024)
        mem_used_mb = mem_total_mb - mem_avail_mb
        mem_percent = mem.percent  # (이미 psutil이 계산해줌)

        # 4. SSD 온도 (smartctl)
        ssd_temp = get_ssd_temp("nvme0")

        # 5·6. Disk/Network I/O: 직전 호출 이후 변화량을 초당 MB로 환산
        # (예전에는 같은 순간에 두 번 재서 빼느라 항상 0이었다)
        disk_read_mb, disk_write_mb, net_down_mb, net_up_mb = _io_rates_mb_per_sec()

        # 7. Disk Usage (psutil)
        # 루트('/') 파일시스템의 사용량을 가져옵니다.
        disk_usage = psutil.disk_usage("/")
        disk_total_gb = disk_usage.total / (1024 * 1024 * 1024)
        disk_used_gb = disk_usage.used / (1024 * 1024 * 1024)
        disk_percent = disk_usage.percent

        # --- JSON으로 데이터 반환 ---
        stats = {
            "cpu_temp": cpu_temp,
            "cpu_usage": cpu_usage,
            "ram_used_mb": round(mem_used_mb, 1),
            "ram_total_mb": round(mem_total_mb, 1),
            "ram_percent": mem_percent,
            "ssd_temp": ssd_temp,
            "disk_total_gb": round(disk_total_gb, 1),
            "disk_used_gb": round(disk_used_gb, 1),
            "disk_percent": disk_percent,
            "net_download_mb": round(net_down_mb, 2),
            "net_upload_mb": round(net_up_mb, 2),
            "disk_read_mb": round(disk_read_mb, 2),
            "disk_write_mb": round(disk_write_mb, 2),
        }
        return jsonify({"status": "success", "data": stats}), 200

    except Exception as e:
        print(f"Error in /api/system/stats: {e}", file=sys.stderr)
        return jsonify({"status": "error", "message": str(e)}), 500


# --- 에어컨 예약 ---
# 인덱스 매핑 (chatbot.py의 _aircon_index와 동일)
# 0=off, 1=on(raw), 2=power_cool
# 3~15: 냉방 약풍 18~30도, 16~28: 냉방 중풍, 29~41: 냉방 강풍, 42~54: 냉방 자동풍
# 55~67: 제습 약풍, 68~80: 제습 중풍, 81~93: 제습 강풍, 94~106: 제습 자동풍
_SCHED_COOL_BASE  = {"low": 3,  "mid": 16, "high": 29, "auto": 42}
_SCHED_DEHUM_BASE = {"low": 55, "mid": 68, "high": 81, "auto": 94}


def _aircon_cmd_index(mode, wind, temperature):
    """DB ENUM 값(mode: cool/dry, wind: auto/low/mid/high)으로 Arduino 인덱스 반환"""
    t = max(0, min(12, int(temperature) - 18))
    if mode == "cool":
        return _SCHED_COOL_BASE.get(wind, _SCHED_COOL_BASE["auto"]) + t
    if mode == "dry":
        return _SCHED_DEHUM_BASE.get(wind, _SCHED_DEHUM_BASE["auto"]) + t
    return 1


def _execute_aircon_schedule(schedule):
    """pending 상태인 예약 1건을 실행하고 status를 done으로 업데이트"""
    sid = schedule["id"]
    action = schedule["action"]
    if action == "off":
        send_command_to_arduino("SEND 0,5")
    else:
        send_command_to_arduino("SEND 1,5")
        time.sleep(2)
        idx = _aircon_cmd_index(schedule["mode"], schedule["wind"], schedule["temperature"])
        send_command_to_arduino(f"SEND {idx},5")
    _db_execute("UPDATE aircon_schedule SET status='done' WHERE id=%s", (sid,))
    print(f"[scheduler] aircon_schedule id={sid} action={action} done")



def _check_aircon_schedules():
    """1분마다 실행: pending 예약 중 scheduled_at <= now() 인 항목 처리"""
    try:
        rows = _db_fetchall(
            "SELECT * FROM aircon_schedule WHERE status='pending' AND scheduled_at <= NOW()"
        )
        for row in rows:
            try:
                _execute_aircon_schedule(row)
            except Exception as e:
                print(f"[scheduler] error executing schedule id={row['id']}: {e}", file=sys.stderr)
    except Exception as e:
        print(f"[scheduler] _check_aircon_schedules error: {e}", file=sys.stderr)


@app.route("/api/schedule/aircon", methods=["POST"])
@login_required
def create_aircon_schedule():
    body = request.get_json(silent=True) or {}
    action = body.get("action")
    scheduled_at_str = body.get("scheduled_at")

    if action not in ("on", "off"):
        return jsonify({"status": "error", "message": "action은 'on' 또는 'off'여야 합니다."}), 400
    if not scheduled_at_str:
        return jsonify({"status": "error", "message": "scheduled_at은 필수입니다."}), 400

    try:
        scheduled_at = datetime.fromisoformat(scheduled_at_str)
    except ValueError:
        return jsonify({"status": "error", "message": "scheduled_at 형식이 올바르지 않습니다. (ISO 8601)"}), 400

    if scheduled_at <= datetime.now():
        return jsonify({"status": "error", "message": "예약 시간은 현재 시각 이후여야 합니다."}), 400

    temperature, mode, wind = None, None, None
    if action == "on":
        temperature = body.get("temperature")
        mode = body.get("mode", "cool")
        wind = body.get("wind", "auto")

        if temperature is None or not (18 <= int(temperature) <= 30):
            return jsonify({"status": "error", "message": "temperature는 18~30 사이의 값이어야 합니다."}), 400
        if mode not in ("cool", "dry"):
            return jsonify({"status": "error", "message": "mode는 'cool' 또는 'dry'여야 합니다."}), 400
        if wind not in ("auto", "low", "mid", "high"):
            return jsonify({"status": "error", "message": "wind는 'auto', 'low', 'mid', 'high' 중 하나여야 합니다."}), 400

    try:
        if _db_fetchone(
            "SELECT id FROM aircon_schedule WHERE scheduled_at=%s AND status='pending'",
            (scheduled_at,),
        ):
            return jsonify({"status": "error", "message": "이미 예약된 시간입니다."}), 409
        new_id = _db_insert(
            "INSERT INTO aircon_schedule (action, scheduled_at, temperature, mode, wind) VALUES (%s, %s, %s, %s, %s)",
            (action, scheduled_at, temperature, mode, wind),
        )
        row = format_rows_datetime([_db_fetchone("SELECT * FROM aircon_schedule WHERE id=%s", (new_id,))])[0]
        return jsonify({"status": "success", "data": row}), 201
    except mysql.connector.Error as e:
        print(f"DB error on POST /schedule/aircon: {e}", file=sys.stderr)
        return jsonify({"status": "error", "message": "DB 오류가 발생했습니다."}), 500


@app.route("/api/schedule/aircon", methods=["GET"])
@login_required
def list_aircon_schedules():
    try:
        rows = format_rows_datetime(_db_fetchall("SELECT * FROM aircon_schedule ORDER BY scheduled_at ASC"))
        return jsonify({"status": "success", "data": rows}), 200
    except mysql.connector.Error as e:
        print(f"DB error on GET /schedule/aircon: {e}", file=sys.stderr)
        return jsonify({"status": "error", "message": "DB 오류가 발생했습니다."}), 500


@app.route("/api/schedule/aircon/bulk", methods=["DELETE"])
@login_required
def bulk_delete_aircon_schedules():
    body = request.get_json(silent=True) or {}
    status_filter   = body.get("status")
    older_than_days = body.get("older_than_days")

    if status_filter and status_filter not in ("cancelled", "done"):
        return jsonify({"status": "error", "message": "status는 'cancelled' 또는 'done'만 허용됩니다."}), 400

    conditions = ["status != 'pending'"]
    params = []
    if status_filter:
        conditions.append("status = %s")
        params.append(status_filter)
    if older_than_days is not None:
        try:
            params.append(int(older_than_days))
        except (TypeError, ValueError):
            return jsonify({"status": "error", "message": "older_than_days는 정수여야 합니다."}), 400
        conditions.append("scheduled_at < NOW() - INTERVAL %s DAY")

    try:
        deleted = _db_execute(f"DELETE FROM aircon_schedule WHERE {' AND '.join(conditions)}", params)
        return jsonify({"status": "success", "deleted": deleted}), 200
    except mysql.connector.Error as e:
        print(f"DB error on DELETE /schedule/aircon/bulk: {e}", file=sys.stderr)
        return jsonify({"status": "error", "message": "DB 오류가 발생했습니다."}), 500


@app.route("/api/schedule/aircon/<int:schedule_id>", methods=["DELETE"])
@login_required
def cancel_aircon_schedule(schedule_id):
    try:
        affected = _db_execute(
            "UPDATE aircon_schedule SET status='cancelled' WHERE id=%s AND status='pending'",
            (schedule_id,),
        )
        if affected == 0:
            return jsonify({"status": "error", "message": "예약을 찾을 수 없거나 이미 완료/취소된 상태입니다."}), 404
        return jsonify({"status": "success"}), 200
    except mysql.connector.Error as e:
        print(f"DB error on DELETE /schedule/aircon/{schedule_id}: {e}", file=sys.stderr)
        return jsonify({"status": "error", "message": "DB 오류가 발생했습니다."}), 500


# --- CCTV 설정 헬퍼 ---
def _read_cctv_config():
    try:
        with open(CCTV_CONFIG_FILE, "r") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {"resolution": "1280x960", "fps": 30}


def _write_cctv_config(config):
    with open(CCTV_CONFIG_FILE, "w") as f:
        json.dump(config, f)


@app.route("/api/system/cctv/config", methods=["GET"])
@login_required
def get_cctv_config():
    config = _read_cctv_config()
    return jsonify({
        "status": "success",
        "data": {
            "current": config,
            "supported": CCTV_SUPPORTED_OPTIONS,
        }
    }), 200


@app.route("/api/system/cctv/config", methods=["POST"])
@login_required
def set_cctv_config():
    body = request.get_json(silent=True) or {}
    resolution = body.get("resolution")
    fps = body.get("fps")

    valid_pairs = {
        (opt["resolution"], f) for opt in CCTV_SUPPORTED_OPTIONS for f in opt["fps"]
    }
    if (resolution, fps) not in valid_pairs:
        return jsonify({"status": "error", "message": "지원하지 않는 해상도/FPS 조합입니다."}), 400

    _write_cctv_config({"resolution": resolution, "fps": fps})

    input_plugin = f"input_uvc.so -d /dev/cctv -r {resolution} -f {fps}"
    output_plugin = "output_http.so -p 8080 -l 127.0.0.1"
    try:
        subprocess.run(["pm2", "delete", "cctv"], check=True, capture_output=True)
        subprocess.run(
            ["pm2", "start", "mjpg_streamer", "--name", "cctv",
             "--", "-i", input_plugin, "-o", output_plugin],
            check=True, capture_output=True,
        )
        subprocess.run(["pm2", "save"], check=True, capture_output=True)
    except subprocess.CalledProcessError as e:
        err = e.stderr.decode(errors="replace") if e.stderr else str(e)
        return jsonify({"status": "error", "message": f"CCTV 재시작 실패: {err}"}), 500

    return jsonify({"status": "success", "data": {"resolution": resolution, "fps": fps}}), 200


# --- 재부팅 스케줄 헬퍼 ---
def _read_reboot_schedule():
    try:
        with open(REBOOT_SCHEDULE_FILE, "r") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {"enabled": False, "hour": 4, "minute": 0}


def _write_reboot_schedule(config):
    with open(REBOOT_SCHEDULE_FILE, "w") as f:
        json.dump(config, f)


def _do_reboot():
    print("[reboot] scheduled reboot triggered", flush=True)
    subprocess.Popen(["sudo", "reboot"])


def _apply_reboot_schedule(cfg: dict) -> None:
    """scheduler 전역에 재부팅 cron job을 등록/갱신/제거한다."""
    global scheduler
    if scheduler is None:
        return
    if scheduler.get_job("reboot_scheduler"):
        scheduler.remove_job("reboot_scheduler")
    if cfg.get("enabled"):
        scheduler.add_job(
            _do_reboot,
            "cron",
            hour=int(cfg["hour"]),
            minute=int(cfg["minute"]),
            id="reboot_scheduler",
        )
        print(f"[reboot] scheduled at {cfg['hour']:02d}:{cfg['minute']:02d} daily", flush=True)


@app.route("/api/system/reboot-schedule", methods=["GET"])
@login_required
def get_reboot_schedule():
    return jsonify({"status": "success", "data": _read_reboot_schedule()}), 200


@app.route("/api/system/reboot-schedule", methods=["POST"])
@login_required
def set_reboot_schedule():
    body = request.get_json(silent=True) or {}
    enabled = bool(body.get("enabled", False))
    try:
        hour = int(body.get("hour", 4))
        minute = int(body.get("minute", 0))
    except (TypeError, ValueError):
        return jsonify({"status": "error", "message": "hour/minute는 정수여야 합니다."}), 400
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return jsonify({"status": "error", "message": "유효하지 않은 시간입니다."}), 400

    cfg = {"enabled": enabled, "hour": hour, "minute": minute}
    _write_reboot_schedule(cfg)
    _apply_reboot_schedule(cfg)
    return jsonify({"status": "success", "data": cfg}), 200


@app.route("/api/torch", methods=["POST"])
@login_required
def torch_control():
    action = (request.get_json(silent=True) or {}).get("action")
    if action not in ("on", "off"):
        return jsonify({"error": "invalid action"}), 400
    try:
        res = requests.post(f"http://{S20_HOST}/torch/{action}", timeout=3)
        return jsonify({"torch": action, "ok": res.status_code == 200})
    except Exception as e:
        return jsonify({"error": str(e)}), 502


# --- 5. 서버 실행 (기존 server.py + server.js) ---
if __name__ == "__main__":
    try:
        # DB 커넥션 풀 생성 (Node.js의 connectionLimit: 10과 동일하게 설정)
        db_pool = mysql.connector.pooling.MySQLConnectionPool(
            pool_name="mypool", pool_size=10, **DB_CONFIG
        )
        print("Database connection pool created successfully.")

        # DB 테이블 초기화 (기존 server.py 로직, 단 원격 DB에 실행)
        print("Initializing database tables (IF NOT EXISTS)...")
        conn = db_pool.get_connection()
        cursor = conn.cursor()
        # 'aircon_data' DB는 이미 있다고 가정 (dbPool.js에 명시됨)
        # cursor.execute("CREATE DATABASE IF NOT EXISTS aircon_data")
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS history (
                id INT AUTO_INCREMENT PRIMARY KEY,
                command VARCHAR(255) NOT NULL,
                response VARCHAR(255),
                timestamp DATETIME NOT NULL
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS sensor_data (
                id INT AUTO_INCREMENT PRIMARY KEY,
                temperature DECIMAL(5,2) NOT NULL,
                humidity DECIMAL(5,2) NOT NULL,
                timestamp DATETIME NOT NULL
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INT AUTO_INCREMENT PRIMARY KEY,
                username VARCHAR(255) NOT NULL UNIQUE,
                password_hash VARCHAR(255) NOT NULL,
                is_active BOOLEAN NOT NULL DEFAULT FALSE,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS dust_data (
                id INT AUTO_INCREMENT PRIMARY KEY,
                pm1_0 INT NOT NULL,
                pm2_5 INT NOT NULL,
                pm10  INT NOT NULL,
                timestamp DATETIME NOT NULL
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS aircon_schedule (
                id           INT AUTO_INCREMENT PRIMARY KEY,
                action       ENUM('on', 'off') NOT NULL,
                scheduled_at DATETIME NOT NULL,
                temperature  INT,
                mode         ENUM('cool', 'dry') DEFAULT 'cool',
                wind         ENUM('auto', 'low', 'mid', 'high') DEFAULT 'auto',
                status       ENUM('pending', 'done', 'cancelled') DEFAULT 'pending',
                created_at   DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # --- Redis 클라이언트 생성 ---
        # global redis_client
        redis_client = redis.StrictRedis(
            host=REDIS_HOST, port=REDIS_PORT, db=REDIS_DB, decode_responses=False
        )
        # 테스트용 Redis ping
        redis_client.ping()
        print("Redis client connected successfully.")

        conn.commit()
        cursor.close()
        conn.close()
        print("Database tables initialized successfully.")
    except redis.exceptions.ConnectionError as e:
        print(f"Error connecting to Redis: {e}", file=sys.stderr)
        sys.exit(1)
    except mysql.connector.Error as e:
        print(f"Error initializing database: {e}", file=sys.stderr)
        sys.exit(1)

    # 백그라운드 센서 데이터 수집 — 둘 다 다음 5분 정각에 첫 실행
    _schedule_next_5min(read_and_save_dht_data_task)
    _schedule_next_5min(read_and_save_dust_data_task)
    print("Background sensor threads started (DHT22 + Dust).")

    # 에어컨 예약 스케줄러 — 1분마다 pending 항목 체크
    scheduler = BackgroundScheduler(daemon=True)
    scheduler.add_job(_check_aircon_schedules, "cron", second=0, id="aircon_scheduler")
    # 재부팅 스케줄 — 저장된 설정이 있으면 등록
    _apply_reboot_schedule(_read_reboot_schedule())
    scheduler.start()
    print("Aircon schedule checker started (interval: 1 min).")

    # 아두이노 두 대를 미리 연결 (포트를 열 때 리셋되는 2초를 첫 명령 전에 끝낸다)
    threading.Thread(target=_warm_up_serial_ports, daemon=True).start()

    # 온습도·에어컨 빛센서는 백그라운드에서 읽고, API는 최신 값을 바로 돌려준다
    threading.Thread(target=_dht_poll_loop, daemon=True).start()
    threading.Thread(target=_aircon_light_poll_loop, daemon=True).start()
    psutil.cpu_percent(interval=None)  # 첫 /system/stats 호출의 CPU 사용률 기준점
    _io_rates_mb_per_sec()

    # Flask 서버 실행 (Node.js 포트 5000번, 모든 IP에서 접근 가능)
    print(f"Starting server on http://127.0.0.1:{SERVER_PORT}")
    app.run(host="127.0.0.1", port=SERVER_PORT, debug=False)
