# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Flask-based smart home backend server designed to run on a **Raspberry Pi 5**. It consolidates what was previously a Node.js server and a separate Python hardware script into a single `app.py`. It serves a pre-built React app from `dist/` and exposes REST APIs for hardware control, sensor data, user auth, and system monitoring.

A **Wemos D1 (ESP8266)** module running `Arduino/Sensor/Sensor.ino` connects to the local WiFi and serves PMS7003 dust sensor data at `http://<IP>/dust`. The Raspberry Pi backend polls this endpoint every 5 minutes.

## Running the Server

```bash
# pm2로 관리 (권장)
pm2 start venv/bin/python3 --name backend -- app.py
pm2 start /usr/local/bin/mjpg_streamer --name cctv -- \
  -i "/usr/local/lib/mjpg-streamer/input_uvc.so -d /dev/cctv -r 1280x960 -f 30" \
  -o "/usr/local/lib/mjpg-streamer/output_http.so -p 8080 -l 127.0.0.1 -w /usr/local/share/mjpg-streamer/www"
pm2 start venv/bin/python3 --name audio-rtc -- audio_webrtc.py
pm2 start /usr/local/bin/ttyd --name ttyd -- --port 7681 --interface lo --writable --check-origin --base-path /console-ws bash

# 직접 실행 (포그라운드)
python3 app.py
```

The server listens on `http://127.0.0.1:5000` (외부 접속은 nginx 경유만 허용. 5000/5001/8080/8083/7681과 MariaDB 3306 모두 127.0.0.1에만 바인딩 — 2026-12-05 보안 점검).

**Prerequisites before starting:**
- MariaDB running at `127.0.0.1:3306`, database `smart_home`, user `master`/`1234`
- Redis running at `localhost:6379`
- `.env`에 `SECRET_KEY`(32자 이상 무작위, 커밋 금지)와 `COOKIE_SECURE=true` — `app.py`가 `load_dotenv()`로 읽는다. SECRET_KEY가 없으면 서버가 시작되지 않는다 (2026-12-07: 예전 기본값이 공개 저장소에 있어 토큰 위조가 가능했음)
- React frontend built to `dist/` (the server serves `dist/index.html` for all non-API routes)
- `DUST_SENSOR_URL` environment variable set to `http://<Wemos D1 IP>/dust`
- `S20_HOST` environment variable set to `<S20 IP>:8282` (Termux torch server)

On startup, `app.py` auto-creates the `history`, `sensor_data`, `users`, `dust_data`, `aircon_schedule` tables if they don't exist.

## Architecture

The entire backend is a **single file**: `app.py`. There are no modules or packages.

### Key Sections in app.py

| Lines | Purpose |
|-------|---------|
| 1–55 | Config constants and global `app`, `db_pool`, `redis_client`, `DUST_SENSOR_URL`, `CCTV_CONFIG_FILE`, `CCTV_SUPPORTED_OPTIONS` |
| 56–250 | Auth helpers: `get_db_connection()`, DB 헬퍼 함수 5개, `login_required` decorator, token helpers, cookie helpers |
| 250–360 | Hardware: `send_command_to_arduino()`, `_schedule_next_5min()`, `read_and_save_dht_data_task()`, `read_and_save_dust_data_task()` |
| 360–800 | Arduino/sensor API endpoints |
| 800~ | React SPA catch-all, user auth/profile endpoints, system stats, CCTV config API, reboot schedule API, aircon schedule API |

### DB 헬퍼 함수

`get_db_connection()` 바로 아래 5개의 공통 헬퍼가 정의되어 있다. 모든 DB 접근은 이 헬퍼를 통해 커넥션/커서 관리를 일원화한다.

| 함수 | 반환 | 용도 |
|------|------|------|
| `_db_fetchone(query, params)` | `dict \| None` | SELECT 단일 행 |
| `_db_fetchall(query, params)` | `list[dict]` | SELECT 다중 행 |
| `_db_insert(query, params)` | `int` (lastrowid) | INSERT |
| `_db_execute(query, params)` | `int` (rowcount) | UPDATE / DELETE |
| `_record_history(command, response)` | `None` | `history` 테이블 기록 — `_db_insert` 래퍼, 에러는 출력만 하고 삼킴 |

`send_command_to_arduino()`는 아두이노 응답 후 `_record_history()`를 호출한다. `_execute_aircon_schedule()`도 `send_command_to_arduino()` 경유이므로 별도 기록 불필요.

### Background Tasks

두 백그라운드 스레드 태스크가 5분 정각(:00, :05, :10, …)마다 실행된다.

- `read_and_save_dht_data_task()` — DHT22 캐시 값을 `sensor_data`에 저장

상시 폴링 스레드 (서버 시작 시 기동, 2026-12-07):

- `_dht_poll_loop()` — DHT22를 3초마다 읽어 `_dht_cache`에 마지막 성공 값 저장. `/api/arduino/dht-sensor`와 5분 저장 작업은 센서를 직접 읽지 않고 이 캐시(60초 이내)를 쓴다. 요청마다 직접 읽으면 실패 시 응답이 10초까지 걸리고 동시 읽기가 충돌했다
- `_aircon_light_poll_loop()` — 아두이노 `LIGHT`를 0.5초마다 읽어 최근 5개(`recent_values`)를 유지. `aircon-status` API는 이 값을 바로 반환하고, 프론트는 `recent_values` 중 하나라도 threshold 이상이면 ON으로 본다
- `/api/system/stats` — CPU는 `cpu_percent(interval=None)`, 디스크·네트워크는 직전 호출 대비 초당 MB(`_io_rates_mb_per_sec()`)
- `read_and_save_dust_data_task()` — Wemos D1의 `/dust` 엔드포인트 GET 후 `dust_data` 저장
- `_schedule_next_5min(fn)` — 다음 5분 정각까지 남은 시간을 계산해 `threading.Timer`로 예약하는 공통 헬퍼

APScheduler `BackgroundScheduler`가 실행하는 cron job 목록:

- `_check_aircon_schedules()` — **매분 정각**(`second=0`): `aircon_schedule`에서 `status='pending' AND scheduled_at <= NOW()` 항목 조회 → Arduino 명령 전송 → `status='done'`
- `_do_reboot()` — **매일 지정 시각**(사용자 설정): `sudo reboot` 실행. `reboot_schedule.json`에서 `enabled/hour/minute` 로드. 서버 시작 시 `_apply_reboot_schedule()`로 job 등록, API 호출 시 동적 갱신.

`scheduler` 전역 변수 주의: 모듈 레벨에서 타입 어노테이션(`scheduler: BackgroundScheduler | None = None`)이 있으면 함수/블록 안에서 `global scheduler` 선언 불가 — Python이 "annotated name can't be global" SyntaxError를 냄. `if __name__ == '__main__':` 블록은 이미 모듈 스코프라 `global` 불필요.

### Authentication Flow

- **Access token**: HS256 JWT, 30-minute expiry, HttpOnly cookie (`access_token_cookie`)
- **Refresh token**: UUID stored in Redis with key `refresh:<uuid>`, 7-day TTL; rotation on every use
- **`login_required` decorator**: reads token from `Authorization: Bearer` header or `access_token_cookie` cookie

### Hardware Dependencies (Raspberry Pi 5 specific)

- **DHT22 sensor**: GPIO pin 26 (물리 핀 37), `adafruit-circuitpython-dht` 라이브러리, `use_pulseio=False` 필수
  - lgpio는 pip 설치 불가 → `sudo apt install python3-lgpio` 후 venv에 심볼릭 링크
- **Arduino**: serial on `/dev/arduino` at 9600 baud — **영구 연결(persistent)** + `threading.Lock` 동기화
  - udev 룰 `/etc/udev/rules.d/99-arduino.rules`로 `/dev/arduino` 고정 심볼릭 링크 (VID:2341/PID:0043, Arduino Uno 정품). ttyACM 번호 변동 무관.
  - `_arduino_cmd(command)` 헬퍼가 연결 관리. 첫 연결 시 2s 대기, 이후 ~20–50ms
  - USB 끊김 대비: `select()`로 5초 하드 타임아웃 적용 — pyserial `timeout`은 USB 재연결 상황에서 OS 레벨 블로킹을 막지 못함
  - **Arduino 업로드 시 반드시 `pm2 stop backend` 먼저 실행** (포트 점유로 업로드 실패)
- **TENT6000 빛센서**: Arduino A0 핀 연결. `LIGHT` 명령으로 5회 median 샘플 반환 (50ms). threshold ≥ 20 = ON
- **Wemos D1 (ESP8266)**: WiFi HTTP server, polls `/dust` for PMS7003 data (`DUST_SENSOR_URL`)
  - 정적 IP `192.168.0.38` 고정 — `Sensor.ino`의 `WiFi.config()`로 설정 (DHCP 재할당 방지)
- **서보 Arduino (Servo.ino)**: serial on `/dev/ttyUSB0` (CH340 클론) at 9600 baud — 영구 연결 + `threading.Lock`
  - `_servo_cmd(command, drop_if_busy=False)` 헬퍼, 응답 없음 (write only). `select()`로 5초 write 타임아웃 적용. 웹 UI(`/api/servo/move`)는 `drop_if_busy=True`: 포트가 사용 중이면 기다리지 않고 버린다(`skipped: true`) — 누르고 있으면 0.2초마다 오는 명령이 밀렸다가 한꺼번에 실행되는 것 방지
- **시리얼 미리 연결**: 두 보드 모두 포트를 열면 리셋돼 2초를 기다려야 하므로, 서버 시작 시 `_warm_up_serial_ports()` 스레드가 `/dev/arduino`·`/dev/ttyUSB0`를 미리 연다 (2026-12-07, 첫 명령 지연 해결)
  - 명령: `MOVE left/right/up/down` — 연속 회전형 서보, 1회 명령 = 짧게 1회 구동
  - up/down은 하드웨어 배선 반전으로 백엔드에서 방향 swap (`up`→`down`, `down`→`up` 전송)
  - **업로드 시 반드시 `pm2 stop backend` 먼저 실행**
- **CCTV (Logitech C270)**: `/dev/cctv` (udev 심볼릭 링크, VID:046d/PID:0825, capture 노드만 매칭), mjpg_streamer MJPG 1280x960 30fps
  - udev 룰: `/etc/udev/rules.d/99-webcam.rules` — USB 재연결 후 video 번호 변동 무관
  - **내장 마이크**: ALSA `plughw:CARD=U0x46d0x825,DEV=0` (카드 이름 기반 — 재부팅 후 카드 번호 변동 무관) — `audio_webrtc.py`(포트 8083)가 WebRTC로 스트리밍. ffmpeg subprocess → PCM 48kHz → aiortc Opus 인코딩. 시그널링: `POST /rtc-offer`. 딜레이 ~50ms
    - ICE 후보에서 docker(172.17.x)는 제외하고, Tailscale(100.64.0.0/10) 주소는 후보로 두되 STUN 질의만 건너뛴다. Tailscale 주소로는 STUN 응답이 없어 offer 처리가 매번 5초씩 걸렸다(2026-12-07, 5.0s → 0.1s). Tailscale 후보까지 빼면 Tailscale로 붙은 맥북에서 연결에 30초 넘게 걸리니 빼지 말 것
    - aiortc는 cryptography와 함께 올릴 것. aiortc 1.14 + cryptography 51 조합은 DTLS 핸드셰이크가 실패해 소리가 안 나온다 (현재 aiortc 1.17.2)
- **S20 플래시라이트**: Galaxy S20에서 Termux + Termux:API + Python HTTP 서버(`~/torch-server.py`) 실행
  - `S20_HOST` 환경변수로 주소 지정 (기본값 `192.168.0.13:8282`)
  - `POST /torch/on`, `POST /torch/off` 엔드포인트를 Flask가 프록시 (`/api/torch`)
- **CPU temp**: `vcgencmd measure_temp` subprocess call
- **NVMe temp**: `sudo smartctl -A /dev/nvme0` (requires passwordless sudo for `smartctl`, `/etc/sudoers.d/smartctl`)

### Database Schema

| Table | Columns |
|-------|---------|
| `users` | `id`, `username` (unique), `password_hash`, `is_active` (BOOL, default FALSE), `created_at` |
| `sensor_data` | `id`, `temperature`, `humidity`, `timestamp` |
| `history` | `id`, `command`, `response`, `timestamp` |
| `dust_data` | `id`, `pm1_0`, `pm2_5`, `pm10`, `timestamp` |
| `aircon_schedule` | `id`, `action` ENUM(on/off), `scheduled_at`, `temperature` INT, `mode` ENUM(cool/dry), `wind` ENUM(auto/low/mid/high), `status` ENUM(pending/done/cancelled), `created_at` |

New users are created with `is_active = FALSE`; an admin must activate accounts manually in the DB.

모든 timestamp는 DB에 로컬 시간(KST)으로 저장되며, API 응답 시 `+09:00` suffix를 붙여 반환한다 (`format_rows_datetime()`).

## API Endpoints

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| POST | `/api/auth/register` | No | Register user |
| POST | `/api/auth/login` | No | Login (HttpOnly cookie 발급) |
| POST | `/api/auth/refresh` | No | Rotate refresh token |
| POST | `/api/auth/logout` | No | Invalidate refresh token in Redis |
| GET | `/api/user/profile` | Yes | Get current user info |
| PUT | `/api/user/update-password` | Yes | Change password |
| DELETE | `/api/user/delete` | Yes | Delete own account |
| POST | `/api/arduino/send-command` | Yes | Send command to Arduino, logs to `history` (프론트·챗봇 모두 이 함수 경유) |
| GET | `/api/arduino/aircon-status` | Yes | TENT6000 빛센서로 에어컨 ON/OFF 반환 (`is_on`, `light_value`, `threshold`) |
| GET | `/api/internal/aircon-status` | No (localhost) | chatbot.py 전용 내부 API — 127.0.0.1만 허용. **`/api/internal/*`은 nginx에서 404로 막는다** (nginx 경유 요청도 Flask에는 127.0.0.1로 보이므로 앱의 IP 검사만으로는 외부 차단이 안 됨) |
| POST | `/api/internal/arduino/send` | No (localhost) | chatbot.py 전용 내부 API — `{"command":"SEND X,Y"}` |
| GET | `/api/arduino/dht-sensor` | Yes | Live DHT22 reading |
| GET | `/api/arduino/dht-history` | Yes | Paginated `sensor_data` (`?page=&limit=`) |
| GET | `/api/arduino/dht-history/today` | Yes | 오늘 온습도 전체 (ASC) |
| GET | `/api/arduino/dht-history/seek` | Yes | timestamp 기준 페이지 번호 반환 |
| GET | `/api/arduino/aircon-history` | Yes | Paginated `history` (`?page=&limit=`) |
| GET | `/api/arduino/aircon-history/seek` | Yes | timestamp 기준 페이지 번호 반환 |
| GET | `/api/arduino/dust-sensor` | Yes | 최신 미세먼지 1건 조회 |
| GET | `/api/arduino/dust-history` | Yes | Paginated `dust_data` (`?page=&limit=`) / 범위 조회 (`?from=&to=`, ISO 8601 UTC) |
| GET | `/api/arduino/dust-history/today` | Yes | 오늘 미세먼지 전체 (ASC) |
| GET | `/api/arduino/environment-history` | Yes | 온습도+미세먼지 5분 버킷 JOIN (`?page=&limit=`) |
| GET | `/api/system/stats` | Yes | CPU/RAM/disk/network stats |
| GET | `/api/system/cctv/config` | Yes | 현재 CCTV 해상도/FPS 및 지원 옵션 조회 |
| POST | `/api/system/cctv/config` | Yes | CCTV 해상도/FPS 변경 (`{"resolution":"1280x960","fps":30}`) — mjpg_streamer pm2 재시작, `cctv_config.json` 저장 |
| GET | `/api/system/reboot-schedule` | Yes | 재부팅 예약 설정 조회 (`enabled`, `hour`, `minute`) |
| POST | `/api/system/reboot-schedule` | Yes | 재부팅 예약 설정 (`{"enabled":true,"hour":4,"minute":0}`) — APScheduler cron, `reboot_schedule.json` 저장, `sudo reboot` |
| POST | `/api/schedule/aircon` | Yes | 에어컨 예약 등록 (`action`, `scheduled_at`, `temperature`, `mode`, `wind`) — 과거 시각 → 400, 동일 시각 pending 중복 → 409 |
| GET | `/api/schedule/aircon` | Yes | 에어컨 예약 목록 전체 조회 (scheduled_at ASC) |
| DELETE | `/api/schedule/aircon/:id` | Yes | 특정 예약 취소 (pending → cancelled) |
| DELETE | `/api/schedule/aircon/bulk` | Yes | 예약 일괄 삭제 (`status`, `older_than_days` 필터, pending 제외) |
| POST | `/api/servo/move` | Yes | PTZ 서보 이동 (`{"direction":"left/right/up/down"}`) — up/down 백엔드에서 swap |
| POST | `/api/torch` | Yes | S20 플래시라이트 제어 (`{"action":"on"/"off"}`) — Termux HTTP 서버 프록시 |
| POST | `/rtc-offer` | Yes | WebRTC 시그널링 — SDP offer 수신 후 answer 반환 (audio_webrtc.py, 포트 8083) |

## Servo.ino (Pan-Tilt 서보)

위치: `Arduino/Servo/Servo.ino`

- Pan(좌우): 핀 9 / Tilt(상하): 핀 10 — 연속 회전형 서보
- 시리얼 명령: `MOVE left/right/up/down`
- `step()` 함수: 20ms 구동 후 중립(90°) 복귀
- 포트: `/dev/ttyUSB0` (CH340 클론, udev 룰 없음)

## Sensor.ino (Wemos D1 / ESP8266)

위치: `Arduino/Sensor/Sensor.ino`

- PMS7003 미세먼지 센서: SoftwareSerial TX→D7(GPIO13), RX→D6(GPIO12)
- `/dust` 엔드포인트로 `pm1_0`, `pm2_5`, `pm10` 반환
- 라즈베리파이 백엔드가 5분마다 이 엔드포인트를 폴링해서 DB에 저장
- 정적 IP `192.168.0.38` — `WiFi.config()`로 고정 (재부팅 후에도 IP 불변)

## Python Dependencies

```
flask flask-cors pyserial adafruit-circuitpython-dht mysql-connector-python bcrypt PyJWT redis psutil requests apscheduler
aiortc aiohttp av
```

### chatbot.py (AI 챗봇 서버, 포트 5001)

**Google Gemini API** (`gemini-2.5-flash-lite`, fallback: `gemini-2.5-flash`) 기반 스마트홈 AI 어시스턴트. 정형화된 JSON API 기반 아키텍처.

```
pip install google-genai python-dotenv
```

`.env` 파일에 `GEMINI_API_KEY=...` 필수 (`.env.example` 참고). 무료 한도: 1,500 RPD / 15 RPM.  
`gemini-flash-latest`는 503 불안정 확인(2026-11-10), `gemini-2.5-flash-lite`가 속도·안정성 최적.

**시리얼 포트 접근**: chatbot.py는 시리얼 포트를 직접 열지 않는다. 모든 하드웨어 제어는 app.py의 내부 API 경유.
- `_is_aircon_on()` → `GET http://localhost:5000/api/internal/aircon-status`
- `tool_control_aircon()` → `POST http://localhost:5000/api/internal/arduino/send`
- `tool_control_torch()` → `POST http://localhost:5000/api/internal/torch`
- `tool_control_servo()` → `POST http://localhost:5000/api/internal/servo/move`

**아키텍처**: 모든 요청이 Gemini JSON API를 경유하는 2-pass 구조.

1. `_build_system_prompt()` — 실시간 센서값(온도/습도/미세먼지), 에어컨 상태, 대기 예약, 시스템 통계를 시스템 프롬프트에 주입
2. `_call_gemini_json()` — `response_mime_type="application/json"`으로 Gemini 호출. 429 시 최대 3회 retry + `FALLBACK_MODEL`(`gemini-2.5-flash-lite`)로 자동 폴백
3. `_execute_actions()` — Gemini가 반환한 `actions` 배열 순회 실행
4. `_synthesize_with_gemini()` — DB 조회가 포함된 결과는 2-pass로 Gemini에게 자연어 합성 위임

**지원 액션 (11종)**:

| 액션 | 동작 |
|------|------|
| `none` | 즉시 reply 텍스트로 답변 |
| `control_aircon` | 에어컨 즉시 제어 (mode/temp/fan) |
| `create_aircon_schedule` | 에어컨 예약 등록 |
| `list_aircon_schedules` | 대기 중인 예약 목록 조회 |
| `cancel_aircon_schedule` | 예약 취소 (id 지정 또는 단건 자동) |
| `control_torch` | S20 플래시라이트 on/off |
| `control_servo` | Pan-Tilt 카메라 방향 이동 |
| `get_sensor_at` | 특정 시점 온습도/미세먼지 조회 |
| `get_sensor_history` | 기간 통계 (평균/최저/최고) |
| `get_aircon_history` | 에어컨 제어 이력/횟수 조회 |
| `vision` | mjpg_streamer 스냅샷 → Gemini 멀티모달 분석 |

복합 명령 지원: `actions` 배열에 여러 액션을 나열하면 순서대로 모두 실행됨.

`lgpio`는 pip으로 설치 불가 (Pi 5). `sudo apt install python3-lgpio` 후 venv에 심볼릭 링크:
```bash
ln -s /usr/lib/python3/dist-packages/lgpio.py venv/lib/python3.13/site-packages/
ln -s /usr/lib/python3/dist-packages/_lgpio.cpython-313-aarch64-linux-gnu.so venv/lib/python3.13/site-packages/
```

## 서비스 자동 시작 (systemd)

재부팅 후 서비스 기동 순서 문제를 방지하기 위해 두 가지 설정이 적용되어 있다.

### pm2 (`/etc/systemd/system/pm2-kam5.service`)
```ini
[Unit]
After=network.target mariadb.service redis.service
Wants=mariadb.service redis.service
```
MariaDB·Redis가 완전히 뜬 후 pm2를 시작해 backend DB 연결 실패를 방지한다.

### nginx (`/etc/systemd/system/nginx.service.d/override.conf`)
```ini
[Unit]
After=network-online.target
Wants=network-online.target
```
DNS가 완전히 준비된 후 nginx를 시작해 upstream 도메인 해석 실패를 방지한다.  
(`network.target`만으로는 DNS 준비 전에 nginx가 시작될 수 있음)

설정 변경 후 반드시 `sudo systemctl daemon-reload` 실행.

## monitor.sh

Standalone shell script (not part of the Flask server) that prints a formatted system stats summary to the terminal using `vcgencmd`, `smartctl`, `free`, `iostat`, and `sar`. Requires `sysstat`, `bc`, and `smartmontools` packages.

## 노션 정리 포맷

사용자가 "노션 정리용 작성해줘" 라고 하면 아래 형식으로 출력한다. 코드블록 없이 raw 마크다운으로 그대로 출력할 것.

```
- [영역] 작업 제목
    - **문제**: 어떤 문제가 있었는지 (한 줄)
    - **원인**: 왜 발생했는지 (한 줄)
    - **해결**:
        - 해결 방법 항목 1
        - 해결 방법 항목 2
```

영역 태그: `[프론트]`, `[백엔드]`, `[프론트 + 백엔드]`, `[아두이노]`, `[챗봇]`  
간결하고 명확하게. 불필요한 부연 설명 없이.
