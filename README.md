# naver-calendar-mcp

네이버 캘린더를 **Claude** 같은 MCP 클라이언트에서 쓸 수 있게 해 주는 비공식 [MCP](https://modelcontextprotocol.io) 서버입니다.
네이버 캘린더가 지원하는 표준 **CalDAV**로 동작하므로 조회·검색·생성·수정·삭제가 모두 됩니다.

> 네이버와 무관한 개인 오픈소스 프로젝트입니다. *Unofficial — not affiliated with NAVER Corp.*

```
Claude ──MCP──▶ naver-calendar-mcp ──CalDAV(HTTPS)──▶ caldav.calendar.naver.com
```

## 할 수 있는 일

| 도구 | 설명 |
|---|---|
| `list_calendars` | 캘린더 목록 (calendar_id, 이름, 색상, 읽기 전용 여부) |
| `list_events` | 기간 내 일정 (반복 일정은 회차별로 펼침, 시간순 정렬) |
| `search_events` | 제목·설명·장소 텍스트 검색 |
| `get_event` | 일정 상세 (설명, 반복 규칙, 알림) |
| `create_event` | 일정 만들기 (종일/시간, 장소, 설명, 반복 RRULE, 알림) |
| `update_event` | 일정 수정 (넘긴 필드만 변경, 시작만 옮기면 길이 유지) |
| `delete_event` | 일정 삭제 (`NCM_ALLOW_DELETE=false`로 끌 수 있음) |

`NCM_READ_ONLY=true`로 실행하면 조회 도구만 노출됩니다.

## 1. 네이버 애플리케이션 비밀번호 발급

CalDAV에는 일반 로그인 비밀번호 대신 **애플리케이션 비밀번호**를 씁니다.

1. 네이버 → 내정보 → 보안설정에서 **2단계 인증**을 켭니다.
2. 같은 화면의 **애플리케이션 비밀번호 관리**에서 새 비밀번호를 생성합니다. (이름 예: `naver-calendar-mcp`)
3. 생성된 비밀번호와 네이버 **ID**를 아래 설정에 넣습니다.

앱 비밀번호는 만료되지 않습니다. 직접 삭제하거나 네이버 비밀번호 변경·2단계 인증 해제 시에만 무효화될 수 있습니다.
메일(IMAP) 등 다른 용도와 겹치지 않게 **이 서버 전용으로 하나** 발급하는 것을 권장합니다.

설정이 맞는지는 다음으로 확인할 수 있습니다.

```bash
NAVER_CALDAV_USERNAME=내ID NAVER_CALDAV_PASSWORD=앱비밀번호 \
  uvx --from git+https://github.com/drsmin/naver-calendar-mcp naver-calendar-mcp --check
```

## 2-A. 내 PC에서 쓰기 (Claude Desktop 등, stdio)

가장 간단한 방법입니다. [uv](https://docs.astral.sh/uv/)가 설치되어 있으면 됩니다.
Claude Desktop의 MCP 설정 파일(`claude_desktop_config.json`)에 추가하세요.

```json
{
  "mcpServers": {
    "naver-calendar": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/drsmin/naver-calendar-mcp", "naver-calendar-mcp"],
      "env": {
        "NAVER_CALDAV_USERNAME": "내ID",
        "NAVER_CALDAV_PASSWORD": "앱비밀번호"
      }
    }
  }
}
```

Claude Code에서는:

```bash
claude mcp add naver-calendar \
  -e NAVER_CALDAV_USERNAME=내ID -e NAVER_CALDAV_PASSWORD=앱비밀번호 \
  -- uvx --from git+https://github.com/drsmin/naver-calendar-mcp naver-calendar-mcp
```

이 방식은 PC가 켜져 있을 때만 동작합니다. 예약 작업(아침 브리핑 등)이나 모바일·웹에서 쓰려면 아래 셀프호스팅을 사용하세요.

## 2-B. 셀프호스팅 (Docker + 원격 커넥터)

홈서버/NAS/VPS에 띄워 두고 Claude의 **커스텀 커넥터**로 연결하는 방식입니다. 웹·모바일·예약 작업 어디서나 쓸 수 있습니다.

```bash
mkdir naver-calendar-mcp && cd naver-calendar-mcp
curl -O https://raw.githubusercontent.com/drsmin/naver-calendar-mcp/main/docker-compose.yml
curl -o .env https://raw.githubusercontent.com/drsmin/naver-calendar-mcp/main/.env.example
vi .env            # 네이버 ID, 앱 비밀번호, NCM_PUBLIC_URL, NCM_ADMIN_PASSWORD 입력
docker compose up -d
curl http://localhost:8000/healthz
```

### 외부 공개 (예: Cloudflare Tunnel)

Claude 서버가 접속해야 하므로 HTTPS 주소가 필요합니다. Cloudflare Tunnel을 쓰고 있다면 Public Hostname을 하나 추가하면 됩니다.

| 항목 | 값 |
|---|---|
| Hostname | `naver-cal.example.com` |
| Service | `http://<도커 호스트 IP>:8000` |

`.env`의 `NCM_PUBLIC_URL`은 이 주소(`https://naver-cal.example.com`)와 정확히 같아야 합니다.

> Cloudflare Access(Zero Trust 로그인)는 이 호스트에 **걸지 마세요.** Claude 서버의 요청은 브라우저 세션이 없어서 막힙니다. 인증은 이 서버의 OAuth가 담당합니다.

### Claude에 커넥터 등록

1. Claude 설정의 커넥터 메뉴에서 **커스텀 커넥터 추가**를 선택합니다.
2. URL에 `https://naver-cal.example.com/mcp`를 입력합니다.
3. 연결을 누르면 로그인 화면이 뜹니다. `NCM_ADMIN_PASSWORD`를 입력하고 **허용**을 누르면 끝입니다.

### 인증이 주기적으로 풀리나요?

아니요. 처음 한 번만 로그인하면 됩니다.

- **Claude ↔ 이 서버:** OAuth 2.1(PKCE, 동적 클라이언트 등록). 액세스 토큰은 1시간마다 만료되지만 Claude가 **리프레시 토큰으로 자동 갱신**합니다. 리프레시 토큰은 180일 동안 유효하고 **갱신할 때마다 기간이 연장**되므로, 180일 넘게 한 번도 쓰지 않는 경우가 아니면 다시 로그인할 일이 없습니다.
- **재시작/업데이트:** 연결 상태는 `/data/oauth.json`(도커 볼륨)에 저장되어 컨테이너를 재시작하거나 이미지를 업데이트해도 유지됩니다. 토큰 원문은 저장하지 않고 해시만 저장합니다.
- **이 서버 ↔ 네이버:** 앱 비밀번호는 만료가 없습니다.

강제로 연결을 끊고 싶으면 볼륨의 `oauth.json`을 지우고 재시작하세요.

## 설정 (환경변수)

| 변수 | 기본값 | 설명 |
|---|---|---|
| `NAVER_CALDAV_USERNAME` | (필수) | 네이버 ID |
| `NAVER_CALDAV_PASSWORD` | (필수) | 네이버 애플리케이션 비밀번호 |
| `NAVER_CALENDAR_TIMEZONE` | `Asia/Seoul` | 시간대 없는 입력의 해석 기준, 출력 시간대 |
| `NAVER_CALDAV_URL` | `https://caldav.calendar.naver.com` | CalDAV 서버 (다른 CalDAV 서버도 동작 가능) |
| `NCM_READ_ONLY` | `false` | 조회 도구만 노출 |
| `NCM_ALLOW_DELETE` | `true` | `delete_event` 노출 여부 |
| `NCM_PUBLIC_URL` | — | (HTTP) 외부 접속 주소. OAuth 발급자/리소스 주소로 쓰임 |
| `NCM_ADMIN_PASSWORD` | — | (HTTP) 커넥터 연결 시 로그인 비밀번호, 8자 이상 |
| `NCM_AUTH` | `oauth` | (HTTP) `oauth` 또는 `none`(내부망 전용, 비권장) |
| `NCM_ALLOWED_REDIRECT_PREFIXES` | `https://claude.ai/,https://claude.com/` | (HTTP) 허용할 OAuth redirect_uri (scheme·호스트 일치 + 경로 접두사), 쉼표 구분. 다른 MCP 클라이언트도 쓰려면 추가하거나 `*` |
| `NCM_FORWARDED_ALLOW_IPS` | `127.0.0.1` | (HTTP) `X-Forwarded-*` 헤더를 믿을 프록시 IP (예: cloudflared 호스트 IP). 로그인 실패 잠금이 IP별로 동작하는 데 쓰임 |
| `NCM_ACCESS_TOKEN_TTL` | `3600` | 액세스 토큰 수명(초) |
| `NCM_REFRESH_TOKEN_TTL_DAYS` | `180` | 리프레시 토큰 수명(일, 사용 시 연장) |
| `NCM_STATE_DIR` | `./data` (도커: `/data`) | OAuth 상태 저장 위치 |
| `NCM_HOST` / `NCM_PORT` | `127.0.0.1` / `8000` (도커: `0.0.0.0`) | HTTP 바인드 주소 |
| `NCM_ALLOWED_HOSTS` | — | 추가로 허용할 Host 헤더 (쉼표 구분) |

## 사용 팁

- 날짜/시간은 ISO 8601로 주고받습니다. `2026-10-12`(종일), `2026-10-12T14:30`(시간대 생략 시 설정 시간대).
- 조회 구간의 `end`는 **그날을 포함**합니다. `start=end=2026-10-12`면 그날 하루 전체입니다.
- 종일 일정의 `end`(생성 시)와 응답의 `last_day`는 **마지막 날(포함)** 입니다.
- 반복 일정은 조회 시 회차별로 펼쳐지지만, **수정·삭제는 반복 전체**에 적용됩니다. (특정 회차만 수정은 아직 미지원)
  반복 일정의 `start`를 바꾸면 **시각만** 반영되고(제외된 회차도 함께 이동), 날짜·요일 변경은 `rrule`로 합니다.
  `end`만 바꿔도 **시각만** 반영됩니다. 종일 반복 일정의 길이를 바꾸려면 한 회차의 `start`와 `end`(마지막 날)를 함께 넘기세요.
- 해석할 수 없는 일정은 건너뛰고 나머지만 돌려줍니다. 이때 응답의 `skipped_event_ids`에 건너뛴 일정의 `event_id`가 담깁니다.
- 아침 브리핑 같은 예약 작업에서는 "네이버 캘린더의 오늘 일정도 포함"처럼 지시하면 `list_events`를 호출합니다.

## 보안 메모

- 앱 비밀번호는 `.env`/시크릿으로만 관리하고 저장소에 커밋하지 마세요. (`.gitignore`에 포함)
- 이 서버는 설정된 CalDAV 호스트로만 요청을 보냅니다. 도구 입력으로 다른 주소를 넘겨도 자격 증명이 새지 않습니다.
- 로그인 화면은 같은 IP에서 10회 실패 시 15분간 잠깁니다. `NCM_ADMIN_PASSWORD`는 길고 무작위로 정하세요.
- 기본적으로 Claude(claude.ai / claude.com)의 콜백만 OAuth redirect로 허용합니다. 로그인 화면에 이동할 주소가 표시되니 확인 후 허용하세요.
- 리프레시 토큰은 사용할 때마다 교체되며, 교체된 토큰이 나중에 다시 쓰이면(탈취 의심) 해당 연결의 토큰을 모두 폐기합니다.
- 일정 수정·삭제는 알려진 캘린더 바로 아래의 일정 리소스에만 허용됩니다.

## 개발

```bash
git clone https://github.com/drsmin/naver-calendar-mcp && cd naver-calendar-mcp
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
pytest            # 가짜 CalDAV 서버로 전체 흐름(OAuth 포함) 테스트 (python -m unittest discover -s tests 도 가능)
ruff check .
naver-calendar-mcp --transport http   # 로컬 HTTP 실행
```

구조:

```
src/naver_calendar_mcp/
  caldav.py   # 경량 비동기 CalDAV 클라이언트 (탐색, REPORT, PUT/GET/DELETE, ETag)
  ical.py     # iCalendar 생성·수정·반복 전개
  service.py  # 도구 로직
  server.py   # MCP 도구 정의
  auth.py     # 내장 OAuth 인가 서버 (단일 사용자)
  app.py      # Streamable HTTP 앱 조립
  cli.py      # 진입점
```

이슈·PR 환영합니다. 네이버 이외의 CalDAV 서버(iCloud, Nextcloud 등)에서 동작 여부도 알려 주세요.

## License

MIT

---

### English summary

Unofficial MCP server for **Naver Calendar** via CalDAV. Tools: list calendars, list/search/get events (recurring events expanded), create/update/delete events.
Run locally over stdio (`uvx --from git+https://github.com/drsmin/naver-calendar-mcp naver-calendar-mcp`) or self-host with Docker as a remote connector protected by a built-in single-user OAuth 2.1 server (DCR + PKCE + rotating refresh tokens persisted to disk, so you log in once).
Credentials: your Naver ID and an *application password* (requires 2-step verification).
