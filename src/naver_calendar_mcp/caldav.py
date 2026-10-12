"""가벼운 비동기 CalDAV 클라이언트 (RFC 4791).

네이버 캘린더에 필요한 만큼만 구현했다:
  - 서비스 탐색: current-user-principal → calendar-home-set → 캘린더 컬렉션
  - calendar-query REPORT(time-range)로 일정 조회
  - PUT / GET / DELETE 로 일정 생성·수정·삭제 (ETag 기반 낙관적 잠금)
"""

from __future__ import annotations

import asyncio
import logging
import posixpath
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import quote, unquote, urljoin, urlsplit
from xml.etree import ElementTree as ET

import httpx2 as httpx

from .config import CalDAVConfig
from .ical import to_utc_stamp

logger = logging.getLogger(__name__)

NS = {
    "d": "DAV:",
    "c": "urn:ietf:params:xml:ns:caldav",
    "cs": "http://calendarserver.org/ns/",
    "ical": "http://apple.com/ns/ical/",
}
for _prefix, _uri in NS.items():
    ET.register_namespace(_prefix if _prefix != "d" else "D", _uri)

USER_AGENT = "naver-calendar-mcp (+https://github.com/drsmin/naver-calendar-mcp)"
DISCOVERY_TTL = 600  # 초


class CalDAVError(RuntimeError):
    """CalDAV 서버와의 통신 오류 (LLM에게 보여줄 수 있는 메시지)."""


class AuthenticationError(CalDAVError):
    pass


class NotFoundError(CalDAVError):
    pass


class ConflictError(CalDAVError):
    pass


@dataclass(frozen=True)
class CalendarInfo:
    id: str  # 서버 기준 경로 (예: /calendar/xxxx/)
    url: str
    name: str
    color: str | None = None
    description: str | None = None
    read_only: bool = False

    def as_dict(self) -> dict[str, Any]:
        data = {
            "calendar_id": self.id,
            "name": self.name,
            "color": self.color,
            "description": self.description,
            "read_only": self.read_only,
        }
        return {k: v for k, v in data.items() if v not in (None, "")}


@dataclass(frozen=True)
class EventResource:
    href: str  # 서버 기준 경로 = event_id
    etag: str | None
    data: str
    calendar: CalendarInfo | None = None


def _q(tag: str) -> str:
    prefix, local = tag.split(":", 1)
    return f"{{{NS[prefix]}}}{local}"


def _propfind_body(*props: str) -> bytes:
    root = ET.Element(_q("d:propfind"))
    prop = ET.SubElement(root, _q("d:prop"))
    for p in props:
        ET.SubElement(prop, _q(p))
    return b'<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(root)


def _calendar_query_body(start: datetime, end: datetime) -> bytes:
    root = ET.Element(_q("c:calendar-query"))
    prop = ET.SubElement(root, _q("d:prop"))
    ET.SubElement(prop, _q("d:getetag"))
    ET.SubElement(prop, _q("c:calendar-data"))
    flt = ET.SubElement(root, _q("c:filter"))
    vcal = ET.SubElement(flt, _q("c:comp-filter"), name="VCALENDAR")
    vevent = ET.SubElement(vcal, _q("c:comp-filter"), name="VEVENT")
    ET.SubElement(vevent, _q("c:time-range"), start=to_utc_stamp(start), end=to_utc_stamp(end))
    return b'<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(root)


def _multiget_body(hrefs: list[str]) -> bytes:
    root = ET.Element(_q("c:calendar-multiget"))
    prop = ET.SubElement(root, _q("d:prop"))
    ET.SubElement(prop, _q("d:getetag"))
    ET.SubElement(prop, _q("c:calendar-data"))
    for href in hrefs:
        ET.SubElement(root, _q("d:href")).text = href
    return b'<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(root)


@dataclass
class _Response:
    href: str
    props: dict[str, ET.Element]


def _parse_multistatus(content: bytes) -> list[_Response]:
    try:
        root = ET.fromstring(content)
    except ET.ParseError as exc:
        raise CalDAVError(f"서버 응답(XML)을 해석하지 못했습니다: {exc}") from exc
    results: list[_Response] = []
    for resp in root.iter(_q("d:response")):
        href_el = resp.find(_q("d:href"))
        if href_el is None or not href_el.text:
            continue
        props: dict[str, ET.Element] = {}
        for propstat in resp.findall(_q("d:propstat")):
            status = propstat.findtext(_q("d:status")) or ""
            if " 200" not in status:
                continue
            prop = propstat.find(_q("d:prop"))
            if prop is None:
                continue
            for child in prop:
                props[child.tag] = child
        results.append(_Response(href=href_el.text.strip(), props=props))
    return results


def _href_text(el: ET.Element | None) -> str | None:
    if el is None:
        return None
    href = el.find(_q("d:href"))
    if href is not None and href.text:
        return href.text.strip()
    return None


def _normalize_path(path: str) -> str:
    """URL 인코딩 차이(%40 vs @ 등)를 무시하고 비교하기 위한 정규화."""
    return quote(unquote(urlsplit(path).path), safe="/@:+~!$&'()*,;=-._")


class CalDAVClient:
    def __init__(self, config: CalDAVConfig, *, transport: httpx.AsyncBaseTransport | None = None):
        self.config = config
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self._calendars: list[CalendarInfo] | None = None
        self._calendars_at = 0.0
        self._lock = asyncio.Lock()

    # -- HTTP --------------------------------------------------------------

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            base = urlsplit(self.config.url)

            async def same_origin_only(request: httpx.Request) -> None:
                # 리다이렉트를 따라가더라도 설정된 CalDAV 호스트 밖으로는 요청하지 않는다.
                if (request.url.scheme, request.url.netloc.decode()) != (base.scheme, base.netloc):
                    raise CalDAVError(f"다른 호스트로의 요청을 차단했습니다: {request.url.host}")

            self._client = httpx.AsyncClient(
                auth=httpx.BasicAuth(self.config.username, self.config.password),
                timeout=self.config.timeout,
                follow_redirects=True,
                headers={"User-Agent": USER_AGENT},
                transport=self._transport,
                event_hooks={"request": [same_origin_only]},
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _abs(self, path_or_url: str) -> str:
        url = urljoin(self.config.url + "/", path_or_url)
        # 자격 증명이 다른 호스트로 새지 않도록 설정된 CalDAV 호스트로만 요청한다.
        base = urlsplit(self.config.url)
        target = urlsplit(url)
        if (target.scheme, target.netloc) != (base.scheme, base.netloc):
            raise CalDAVError(f"허용되지 않은 주소입니다: {path_or_url!r}")
        return url

    async def _request(
        self,
        method: str,
        url: str,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        ok: tuple[int, ...] = (200, 201, 204, 207),
    ) -> httpx.Response:
        req_headers = dict(headers or {})
        if body is not None and "Content-Type" not in req_headers:
            req_headers["Content-Type"] = "application/xml; charset=utf-8"
        try:
            response = await self._http().request(method, self._abs(url), content=body, headers=req_headers)
        except httpx.TimeoutException as exc:
            raise CalDAVError("네이버 CalDAV 서버 응답 시간이 초과되었습니다. 잠시 후 다시 시도하세요.") from exc
        except httpx.HTTPError as exc:
            raise CalDAVError(f"네이버 CalDAV 서버에 연결하지 못했습니다: {exc}") from exc
        if response.status_code in ok:
            return response
        if response.status_code in (401, 403):
            raise AuthenticationError(
                "네이버 CalDAV 인증에 실패했습니다. 네이버 ID와 '애플리케이션 비밀번호'(일반 로그인 비밀번호 아님)를 "
                "확인하세요. 2단계 인증 해제나 비밀번호 변경 시 앱 비밀번호가 무효화될 수 있습니다."
            )
        if response.status_code == 404:
            raise NotFoundError(f"대상을 찾을 수 없습니다: {urlsplit(url).path}")
        if response.status_code == 412:
            raise ConflictError("다른 곳에서 일정이 먼저 수정되었습니다. 일정을 다시 조회한 뒤 시도하세요.")
        raise CalDAVError(f"CalDAV {method} 요청 실패 (HTTP {response.status_code}): {response.text[:300]}")

    async def _propfind(self, url: str, body: bytes, depth: str) -> list[_Response]:
        response = await self._request("PROPFIND", url, body=body, headers={"Depth": depth})
        return _parse_multistatus(response.content)

    # -- 탐색 --------------------------------------------------------------

    async def _discover_principal(self) -> str:
        body = _propfind_body("d:current-user-principal")
        for start in (self.config.url + "/", "/.well-known/caldav"):
            try:
                responses = await self._propfind(start, body, "0")
            except NotFoundError:
                continue
            for resp in responses:
                principal = _href_text(resp.props.get(_q("d:current-user-principal")))
                if principal:
                    return principal
        raise CalDAVError("CalDAV principal을 찾지 못했습니다. NAVER_CALDAV_URL 설정을 확인하세요.")

    async def _discover_home(self, principal: str) -> str:
        responses = await self._propfind(principal, _propfind_body("c:calendar-home-set"), "0")
        for resp in responses:
            home = _href_text(resp.props.get(_q("c:calendar-home-set")))
            if home:
                return home
        raise CalDAVError("calendar-home-set을 찾지 못했습니다.")

    async def list_calendars(self, *, refresh: bool = False) -> list[CalendarInfo]:
        async with self._lock:
            fresh = self._calendars is not None and time.monotonic() - self._calendars_at < DISCOVERY_TTL
            if fresh and not refresh:
                return list(self._calendars or [])
            principal = await self._discover_principal()
            home = await self._discover_home(principal)
            body = _propfind_body(
                "d:resourcetype",
                "d:displayname",
                "ical:calendar-color",
                "c:calendar-description",
                "c:supported-calendar-component-set",
                "d:current-user-privilege-set",
            )
            responses = await self._propfind(home, body, "1")
            calendars: list[CalendarInfo] = []
            for resp in responses:
                rtype = resp.props.get(_q("d:resourcetype"))
                if rtype is None or rtype.find(_q("c:calendar")) is None:
                    continue
                comps = resp.props.get(_q("c:supported-calendar-component-set"))
                if comps is not None:
                    names = {c.get("name", "").upper() for c in comps.findall(_q("c:comp"))}
                    if names and "VEVENT" not in names:
                        continue  # 할 일(VTODO) 전용 컬렉션 등은 제외
                privileges = resp.props.get(_q("d:current-user-privilege-set"))
                read_only = False
                if privileges is not None:
                    granted = {child.tag for p in privileges.findall(_q("d:privilege")) for child in p}
                    read_only = not ({_q("d:write"), _q("d:all"), _q("d:write-content")} & granted)
                path = urlsplit(resp.href).path
                name = (resp.props.get(_q("d:displayname")).text or "").strip() if _q("d:displayname") in resp.props else ""
                color_el = resp.props.get(_q("ical:calendar-color"))
                desc_el = resp.props.get(_q("c:calendar-description"))
                calendars.append(
                    CalendarInfo(
                        id=path,
                        url=self._abs(path),
                        name=name or path.rstrip("/").rsplit("/", 1)[-1],
                        color=(color_el.text or "").strip() or None if color_el is not None else None,
                        description=(desc_el.text or "").strip() or None if desc_el is not None else None,
                        read_only=read_only,
                    )
                )
            self._calendars = calendars
            self._calendars_at = time.monotonic()
            return list(calendars)

    async def get_calendar(self, calendar_id: str) -> CalendarInfo:
        calendars = await self.list_calendars()
        wanted = _normalize_path(calendar_id)
        for cal in calendars:
            if _normalize_path(cal.id) == wanted:
                return cal
        # 이름으로도 찾아준다 (LLM이 이름을 넘기는 경우)
        matches = [c for c in calendars if c.name == calendar_id]
        if len(matches) == 1:
            return matches[0]
        raise NotFoundError(
            f"캘린더를 찾을 수 없습니다: {calendar_id!r}. list_calendars로 calendar_id를 먼저 확인하세요."
        )

    async def resolve_event(self, event_id: str) -> tuple[str, CalendarInfo]:
        """event_id를 검증된 서버 경로와 소속 캘린더로 바꾼다.

        LLM이 넘기는 값이므로 '..' 등을 정규화한 뒤, 알려진 캘린더 '바로 아래'의 리소스만 허용한다.
        (캘린더 컬렉션 자체나 다른 경로를 지우는 일을 막는다)
        """
        url = self._abs(event_id.strip())
        raw_path = unquote(urlsplit(url).path)
        path = posixpath.normpath(raw_path)
        if raw_path.endswith("/") or not posixpath.basename(path):
            raise NotFoundError(f"일정 ID 형식이 아닙니다: {event_id!r} (조회 결과의 event_id를 그대로 사용하세요)")
        parent = posixpath.dirname(path).rstrip("/") + "/"
        for cal in await self.list_calendars():
            if unquote(_normalize_path(cal.id)).rstrip("/") + "/" == parent:
                return _normalize_path(path), cal
        raise NotFoundError(f"알려진 캘린더에 속한 일정이 아닙니다: {event_id!r}")

    # -- 일정 --------------------------------------------------------------

    async def query_events(self, calendar: CalendarInfo, start: datetime, end: datetime) -> list[EventResource]:
        response = await self._request(
            "REPORT", calendar.url, body=_calendar_query_body(start, end), headers={"Depth": "1"}
        )
        results = _parse_multistatus(response.content)
        events: list[EventResource] = []
        missing: list[str] = []
        for resp in results:
            if _normalize_path(resp.href) == _normalize_path(calendar.id):
                continue
            data_el = resp.props.get(_q("c:calendar-data"))
            etag_el = resp.props.get(_q("d:getetag"))
            etag = (etag_el.text or "").strip() or None if etag_el is not None else None
            if data_el is not None and (data_el.text or "").strip():
                events.append(EventResource(href=resp.href, etag=etag, data=data_el.text or "", calendar=calendar))
            else:
                missing.append(resp.href)
        if missing:  # calendar-data를 생략하는 서버 대응
            events.extend(await self._multiget(calendar, missing))
        return events

    async def _multiget(self, calendar: CalendarInfo, hrefs: list[str]) -> list[EventResource]:
        response = await self._request("REPORT", calendar.url, body=_multiget_body(hrefs), headers={"Depth": "1"})
        events = []
        for resp in _parse_multistatus(response.content):
            data_el = resp.props.get(_q("c:calendar-data"))
            if data_el is None or not (data_el.text or "").strip():
                continue
            etag_el = resp.props.get(_q("d:getetag"))
            etag = (etag_el.text or "").strip() or None if etag_el is not None else None
            events.append(EventResource(href=resp.href, etag=etag, data=data_el.text or "", calendar=calendar))
        return events

    async def get_event(self, event_id: str) -> EventResource:
        href, calendar = await self.resolve_event(event_id)
        response = await self._request("GET", href, ok=(200,), headers={"Accept": "text/calendar"})
        return EventResource(href=href, etag=response.headers.get("ETag"), data=response.text, calendar=calendar)

    async def create_event(self, calendar: CalendarInfo, uid: str, data: bytes) -> EventResource:
        safe_uid = "".join(ch for ch in uid.split("@", 1)[0] if ch.isalnum() or ch in "-_") or uuid.uuid4().hex
        href = calendar.id.rstrip("/") + f"/{safe_uid}.ics"
        try:
            response = await self._request(
                "PUT",
                href,
                body=data,
                headers={"Content-Type": "text/calendar; charset=utf-8", "If-None-Match": "*"},
                ok=(200, 201, 204),
            )
        except ConflictError as exc:
            raise ConflictError("같은 UID의 일정이 이미 있습니다.") from exc
        location = response.headers.get("Location")
        final_href = urlsplit(self._abs(location)).path if location else href
        return EventResource(href=final_href, etag=response.headers.get("ETag"), data=data.decode(), calendar=calendar)

    async def update_event(self, event_id: str, data: bytes, etag: str | None) -> EventResource:
        href, calendar = await self.resolve_event(event_id)
        headers = {"Content-Type": "text/calendar; charset=utf-8"}
        if etag:
            headers["If-Match"] = etag
        response = await self._request("PUT", href, body=data, headers=headers, ok=(200, 201, 204))
        return EventResource(href=href, etag=response.headers.get("ETag"), data=data.decode(), calendar=calendar)

    async def delete_event(self, event_id: str, etag: str | None = None) -> None:
        href, _ = await self.resolve_event(event_id)
        headers = {"If-Match": etag} if etag else None
        await self._request("DELETE", href, headers=headers, ok=(200, 204))
