#include <ESP8266WiFi.h>
#include <ESP8266WiFiMulti.h>
#include <ESP8266WebServer.h>
#include <SoftwareSerial.h>

// Wi-Fi 이름·비밀번호는 secrets.h에 둔다 (gitignore 대상, 커밋 금지).
// 처음 받았다면 secrets.h.example을 secrets.h로 복사해서 값을 채운 뒤 업로드.
// Wemos(ESP8266)는 2.4GHz만 연결된다. 5GHz 전용 이름(_5G)은 쓰지 말 것.
// WIFI_SSID2/WIFI_PASSWORD2는 선택이다. 공유기를 바꿀 때 옛 이름과 새 이름을 둘 다 넣어 두면
// 잡히는 쪽에 붙는다(ESP8266WiFiMulti, 2026-12-17 Xiaomi → ipTIME 교체 대비).
#include "secrets.h"
ESP8266WiFiMulti wifiMulti;

// PMS7003: TX→D7(GPIO13), RX→D6(GPIO12)
SoftwareSerial pmsSerial(13, 12);

// MQ-135 공기질 센서
// 핀: A0 (Wemos D1의 유일한 아날로그 핀)
// 연결: AOUT → A0 직결 (모듈 PCB에 부하저항+LM393 내장 → 별도 전압 분배기 불필요)
// 전원: VCC → 3.3V 또는 5V, GND → GND
// 주의: 최초 사용 시 24~48시간 예열 필요 (초기엔 ppm 값이 비정상적으로 높을 수 있음)
const int MQ135_PIN     = A0;
const int MQ135_SAMPLES = 10;   // 노이즈 감소를 위한 평균 샘플 수
const int MQ135_DELAY   = 50;   // 샘플 간 딜레이(ms)

ESP8266WebServer server(80);

struct PmsData {
  uint16_t pm1_0 = 0;
  uint16_t pm2_5 = 0;
  uint16_t pm10  = 0;
  bool valid     = false;
};

PmsData latestDust;

bool readPMS(PmsData& data) {
  if (pmsSerial.available() < 32) return false;

  while (pmsSerial.available() >= 32) {
    if (pmsSerial.read() != 0x42) continue;
    if (pmsSerial.peek() != 0x4D) continue;
    pmsSerial.read();

    uint8_t buf[30];
    pmsSerial.readBytes(buf, 30);

    uint16_t checksum = 0x42 + 0x4D;
    for (int i = 0; i < 28; i++) checksum += buf[i];
    uint16_t received = (buf[28] << 8) | buf[29];
    if (checksum != received) return false;

    data.pm1_0 = (buf[4] << 8) | buf[5];
    data.pm2_5 = (buf[6] << 8) | buf[7];
    data.pm10  = (buf[8] << 8) | buf[9];
    data.valid = true;
    return true;
  }
  return false;
}

// MQ-135 아날로그 값을 읽어 ppm으로 환산
// ADC 10회 평균 → ppm 근사 공식 적용 (데이터시트 기반 선형 근사)
// 반환값 기준: 0~400=좋음, 401~1000=보통, 1001~2000=나쁨, 2001+=위험
float readMQ135Ppm() {
  float total = 0;
  for (int i = 0; i < MQ135_SAMPLES; i++) {
    total += analogRead(MQ135_PIN);
    delay(MQ135_DELAY);
  }
  int avg = total / MQ135_SAMPLES;
  // 선형 근사: ADC 200 → 0ppm 기준점, 최대 5000ppm 스케일
  return max((avg - 200) * 5000.0 / 823.0, 0.0);
}

void setup() {
  Serial.begin(9600);
  pmsSerial.begin(9600);

  // 2026-12-10: 고정 IP(WiFi.config)를 쓰면 Xiaomi 공유기에서 통신이 자주 끊겨(성공률 약 40%) DHCP로 바꿈 (DHCP 시험 28/30 성공).
  // IP는 공유기 DHCP 고정 할당으로 맞춘다: Wemos MAC 2c:f4:32:14:f2:e7 → 192.168.0.38 (2026-12-17 ipTIME)
  WiFi.mode(WIFI_STA);
  WiFi.hostname("wemos-dust");

  WiFi.setSleepMode(WIFI_NONE_SLEEP);
  // (당시) Xiaomi 공유기(2.4GHz ch13)에서 802.11n으로 붙으면 패킷 손실이 커서 g 모드·출력 낮춤으로 안정화
  WiFi.setPhyMode(WIFI_PHY_MODE_11G);
  WiFi.setOutputPower(15.0);
  wifiMulti.addAP(WIFI_SSID, WIFI_PASSWORD);
#ifdef WIFI_SSID2
  wifiMulti.addAP(WIFI_SSID2, WIFI_PASSWORD2);
#endif
  Serial.print("WiFi 연결 중");
  while (wifiMulti.run(10000) != WL_CONNECTED) {
    Serial.print(".");
  }
  Serial.println("\n연결된 Wi-Fi: " + WiFi.SSID());
  Serial.println("\n연결 완료! IP: " + WiFi.localIP().toString());

  // /dust: 미세먼지(PMS7003) + 공기질(MQ-135) 통합 응답
  // 라즈베리파이 백엔드가 5분 정각마다 폴링
  server.on("/dust", []() {
    if (!latestDust.valid) {
      server.send(503, "application/json", "{\"status\":\"error\",\"message\":\"No data yet\"}");
      return;
    }
    float airPpm = readMQ135Ppm();
    String json = "{\"status\":\"success\","
                  "\"pm1_0\":"   + String(latestDust.pm1_0) + ","
                  "\"pm2_5\":"   + String(latestDust.pm2_5) + ","
                  "\"pm10\":"    + String(latestDust.pm10)  + ","
                  "\"air_ppm\":" + String(airPpm, 1)        + "}";
    server.send(200, "application/json", json);
  });

  server.begin();
  Serial.println("웹서버 시작. /dust 로 조회 가능");
}

// Wi-Fi 상태를 5초마다 시리얼에 남기고, 끊기면 다시 연결한다 (2026-12-10 이사 후 연결 끊김 대응)
unsigned long lastWifiCheck = 0;
wl_status_t lastWifiStatus = WL_IDLE_STATUS;

void checkWifi() {
  if (millis() - lastWifiCheck < 5000) return;
  lastWifiCheck = millis();
  wl_status_t st = WiFi.status();
  Serial.printf("[wifi] status=%d ssid=%s rssi=%d ch=%d ip=%s\n", st, WiFi.SSID().c_str(), WiFi.RSSI(),
                WiFi.channel(), WiFi.localIP().toString().c_str());
  if (st != WL_CONNECTED) {
    // WiFi.reconnect()는 마지막 공유기에만 다시 붙으므로, 등록한 이름들을 다시 찾아 붙는다
    if (lastWifiStatus == WL_CONNECTED) Serial.println("[wifi] 연결 끊김 → 등록한 Wi-Fi 다시 찾기");
    if (wifiMulti.run(5000) == WL_CONNECTED) Serial.println("[wifi] 재연결: " + WiFi.SSID());
    st = WiFi.status();
  }
  lastWifiStatus = st;
}

void loop() {
  readPMS(latestDust);
  server.handleClient();
  checkWifi();
}
