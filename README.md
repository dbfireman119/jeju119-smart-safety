# JEJU 119 SMART SAFETY MAP

제주 성산일출축제 시범용 QR 웹 기반 안전관리 시스템입니다.

## 구성
- 관람객 QR 웹: 한국어·영어·중국어·일본어 안내, 위치정보 동의, 브라우저 위치 제공 시작/중단, 긴급 도움 요청
- 안전요원 QR 웹: 별도 접속 코드 인증, 담당 구역 및 위치 제공
- 관리자: 익명 관람객 밀집도, 안전요원 위치, 긴급 요청, 현장 전화번호(관리자 기기 localStorage 저장)
- 관리자 지도: 네이버 지도 JavaScript API v3, 일반지도/위성지도, 10m·50m·100m 격자, 미니 지도 터치 시 메인지도 이동
- 개인정보 보호: 관람객 원본 좌표는 밀집도 계산을 위해 영구 저장하지 않고 10m 익명 격자로 변환. 5명 미만 격자는 개별 표시하지 않음

## 실행
```bash
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
```
- 관람객: `/`
- 관리자: `/admin`
- 안전요원: `/staff`
- QR: `/qr/visitor.png`, `/qr/staff.png`

## Render 배포 설정
- Runtime: Python
- Build Command: `pip install -r requirements.txt`
- Start Command: `uvicorn app.main:app --host 0.0.0.0 --port $PORT`
- Preview는 Free Web Service와 SQLite로 시작합니다. 무료 인스턴스의 재시작/재배포 시 SQLite 데이터가 사라질 수 있습니다. 실제 운영 전 영구 PostgreSQL 및 백업 설정이 필요합니다.

필수 환경변수:
- `ADMIN_PASSWORD`: 관리자 비밀번호
- `STAFF_ACCESS_CODE`: 안전요원 전용 접속 코드
- `PUBLIC_BASE_URL`: 배포된 HTTPS 주소
- `NAVER_MAPS_CLIENT_ID`: NAVER Cloud Platform에서 발급한 Web Dynamic Map Client ID
- 선택: `EVENT_NAME`, `EVENT_LAT`, `EVENT_LON`, `LOCATION_TTL_SECONDS`, `STAFF_TTL_SECONDS`, `HELP_TTL_HOURS`

## 네이버 지도 설정
NAVER Cloud Platform 콘솔에서 Maps Application을 만들고 Web Dynamic Map 서비스를 선택한 다음, Render의 실제 `https://서비스명.onrender.com` 도메인을 Web 서비스 URL에 등록합니다. 발급된 Client ID를 Render 환경변수 `NAVER_MAPS_CLIENT_ID`에 저장합니다. Client Secret은 브라우저에 넣지 않습니다.

## 운영 전 확인
- 관리자 로그인에는 강력한 `ADMIN_PASSWORD`, 안전요원 기능에는 별도 `STAFF_ACCESS_CODE` 설정이 필요합니다.
- 관람객 위치 수집은 브라우저가 활성 상태일 때 중심으로 동작합니다. 화면 꺼짐/백그라운드 위치 전송을 보장하지 않습니다.
- 수집 참여 인원은 전체 축제 관람객 수가 아닙니다. 출입구 집계 및 현장 안전요원 관찰과 함께 해석해야 합니다.
- 정확한 행사장 경계, 무대, 출입구, 대피로, 수용 인원 기준은 공식 행사장 도면으로 확정해야 합니다. 현재 초기 좌표와 미니 지도 범위는 임시값입니다.
- 개인정보·개인위치정보 처리의 법적 근거, 동의문, 처리방침, 접근통제 및 파기 정책은 운영기관 담당부서 검토 후 확정해야 합니다.
- 본 MVP는 보조적 시범 시스템이며 현장 지휘·119 신고를 대체하지 않습니다.
