# AI 챗봇 개선 이력

스마트홈 AI 챗봇(`chatbot.py`) 주요 개선 작업 기록.

---

## v3.0 → v3.1 — 안정성·예측·모델 최적화 (2026-11-10)

### 배경
Gemini 무료 API(15 RPM / 1,500 RPD) 환경에서 간헐적으로 "AI 서비스 연결 중 일시적인 오류" 메시지가 표시되고, "미래 온도 예측" 같은 질문을 처리하지 못하는 문제가 있었다.

---

### 개선 1 — Gemini API Circuit Breaker

**파일**: `chatbot.py`  
**클래스**: `_CircuitBreaker`, 인스턴스 `_gemini_cb`

Gemini API 429(RESOURCE_EXHAUSTED) 에러가 연속 4회 발생하면 60초 동안 API 호출을 차단한다. 차단 중에는 무의미한 재시도를 하지 않아 쿼터를 보호하고, 사용자에게 남은 대기 시간을 포함한 명확한 메시지를 반환한다.

```
연속 429 에러 ≥ 4회 → Circuit OPEN (60초)
                         ↓
        60초 경과 → Circuit 반열림(half-open) → 다음 성공 시 완전 닫힘
```

| 파라미터 | 값 |
|----------|----|
| `fail_threshold` | 4회 |
| `open_duration` | 60초 |

적용 범위: `_call_gemini_json`, `_synthesize_with_gemini`, `_vision_query`

---

### 개선 2 — 로컬 Fallback 처리

**함수**: `_try_local_response(user_message) -> str | None`

Circuit Breaker가 오픈 상태일 때, 간단한 질의는 Gemini 없이 DB 캐시 데이터로 직접 처리한다.

| 패턴 | 처리 |
|------|------|
| 현재 온도/습도 질문 | `_fetch_system_data()` 캐시 반환 |
| 현재 미세먼지 질문 | `_fetch_system_data()` 캐시 반환 |
| 에어컨 상태 질문 | `_is_aircon_on()` 직접 호출 |
| 간단한 인사 | 고정 안내 문구 반환 |
| 그 외 | `None` → Gemini 에러 메시지 그대로 |

`chat()` 라우트에서 circuit open 체크 후 `_try_local_response` → 처리 가능하면 즉시 반환, 불가능하면 Gemini 경유(차단 메시지 반환).

---

### 개선 3 — 미래 온도/습도 예측 액션 (`predict_sensor`)

**함수**: `tool_predict_sensor(args) -> dict`  
**포맷터**: `_format_predict_result(result) -> str`  
**액션 ID**: `"predict_sensor"` (12번째 액션)

과거 7일치 동일 시간대(±30분) 센서 데이터를 평균/최저/최고로 집계해 미래 값을 추정한다.

**파라미터**:
```json
{
  "sensor": "temperature|humidity|temp_humidity|dust",
  "target_time": "YYYY-MM-DD HH:MM:SS"
}
```

**동작 방식**:
1. `target_time`의 시(hour)를 추출
2. 과거 7일간 같은 시간대 ±30분 데이터를 `sensor_data` / `dust_data`에서 조회
3. 평균·최저·최고 계산 후 반환
4. 2-pass 합성(`_synthesize_with_gemini`)에서 불확실성 문구 포함 자연어 합성

**예시 질문**: "미래의 내 방 온도는 어떨지 예측할 수 있어?", "오늘 저녁 10시 온도 어떨까?", "내일 오전 미세먼지 예측해줘"

---

### 개선 4 — 에러 메시지 개선

| 이전 | 이후 |
|------|------|
| "AI 서비스 연결 중 일시적인 오류가 발생했습니다. 잠시 후 다시 시도해 주세요." | 쿼터 초과 시: "AI 사용량 한도에 도달했습니다. 약 N초 후 다시 시도해 주세요." |
| (동일 메시지) | 연결 오류 시: "AI 서비스 연결 중 오류가 발생했습니다. 잠시 후 다시 시도해 주세요." |

---

### 개선 5 — Gemini 모델 벤치마크 및 최적 모델 선정

**변경**: `GEMINI_MODEL = "gemini-flash-latest"` → `"gemini-2.5-flash-lite"`, `FALLBACK_MODEL = "gemini-2.5-flash-lite"` → `"gemini-2.5-flash"`

7개 케이스 (인사, 센서 조회, 에어컨 제어, 예약 생성, 과거 조회, 미래 예측, 복합 명령) 직접 벤치마크 결과:

| 모델 | 성공률 | 평균 응답 | 비고 |
|------|--------|-----------|------|
| `gemini-flash-latest` | - | - | **503 UNAVAILABLE** (불안정·실험적) |
| `gemini-2.0-flash` | 0/7 | - | 404 NOT_FOUND |
| `gemini-2.5-flash` | 6/7 | 1.85s | 쿼터 먼저 소진 |
| **`gemini-2.5-flash-lite`** | **7/7** | **1.39s** | ✅ 최적 선정 |
| `gemini-1.5-flash` | - | - | 404 NOT_FOUND (deprecated) |

`gemini-flash-latest`의 503 에러가 사용자가 경험한 "AI 서비스 연결 중 오류"의 근본 원인이었음이 확인되었다.

---

## v2.0 → v3.0 — 성능·안정성 개선 (2026-09-20)

### 개선 1 — 데이터 캐싱 (`_fetch_system_data`)

`_build_system_prompt()`가 매 요청마다 실행하던 DB 7쿼리 + subprocess를 `_fetch_system_data()`로 분리하고 30초 TTL 캐시를 적용했다.

- `threading.Lock` 기반 thread-safe 캐시
- 에어컨/예약 상태 변경 시 `_invalidate_data_cache()` 즉시 무효화
- `datetime.now()` 등 시간 민감 데이터는 캐시 제외

### 개선 2 — 예약 시간 서버사이드 검증

`create_aircon_schedule` 핸들러에서 Gemini가 계산한 예약 시간을 서버에서도 재검증한다.

- 현재 시각 이전 → 즉시 오류 반환
- 30일 초과 미래 → 즉시 오류 반환

### 개선 3 — Redis 서버사이드 세션 관리

- Redis `chat:session:<UUID>` 키, TTL 30분, 최근 20턴 보존
- `chat()` 라우트가 `session_id` 발급·갱신
- 프론트는 응답의 `session_id`를 localStorage에 저장해 재요청 시 포함
- Redis 불가 시 클라이언트 제공 history로 graceful fallback

---

## v1.0 → v2.0 — Gemini JSON API 기반 2-pass 아키텍처 리팩토링 (2026-09-20)

### 배경
기존 Python-first fast path(A~V) 구조는 의도 분류 로직이 Python 코드에 하드코딩되어 있어 유지보수 복잡도가 높았다.

### 주요 변경

- **fast path 완전 제거**: 모든 요청을 Gemini JSON API로 처리
- **`response_mime_type="application/json"`**: Gemini가 구조화된 JSON(`actions` 배열)을 반환
- **복합 액션 지원**: `actions` 배열에 여러 액션을 나열하면 순서대로 모두 실행
- **2-pass 합성**: DB 조회 결과를 Gemini에게 다시 전달해 자연어 답변 생성
- **fallback 모델**: `gemini-2.5-flash-lite` (주 모델 429 시 자동 전환)
- **11종 액션 정의**: none, control_aircon, create_aircon_schedule, list_aircon_schedules, cancel_aircon_schedule, control_torch, control_servo, get_sensor_at, get_sensor_history, get_aircon_history, vision

---

## 기술 스택 요약

| 항목 | 내용 |
|------|------|
| 언어 | Python 3.13 |
| AI API | Google Gemini `gemini-flash-latest` (무료 15 RPM / 1,500 RPD) |
| 프레임워크 | Flask 2.x |
| 세션 저장 | Redis (TTL 30분) |
| DB | MariaDB (`smart_home`) |
| 하드웨어 제어 | app.py 내부 API 경유 (시리얼 직접 접근 없음) |
| 프로세스 관리 | pm2 (`chatbot` 프로세스, 포트 5001) |
| 플랫폼 | Raspberry Pi 5 (aarch64, Debian) |
