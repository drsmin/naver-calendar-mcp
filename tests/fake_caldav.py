"""테스트용 인메모리 CalDAV 서버 (httpx MockTransport 핸들러).

네이버 서버처럼 principal → calendar-home-set → 캘린더 컬렉션 순서로 탐색되도록 흉내 낸다.
"""

from __future__ import annotations

import base64
import hashlib
from dataclasses import dataclass, field
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree as ET

import httpx2 as httpx

D = "DAV:"
C = "urn:ietf:params:xml:ns:caldav"
A = "http://apple.com/ns/ical/"

PRINCIPAL = "/principals/users/tester/"
HOME = "/calendar/tester/"


@dataclass
class FakeCalendar:
    path: str
    name: str
    color: str = "#03C75A"
    components: tuple[str, ...] = ("VEVENT",)
    read_only: bool = False
    events: dict[str, tuple[str, str]] = field(default_factory=dict)  # href -> (etag, data)


class FakeCalDAV:
    def __init__(self, username: str = "tester", password: str = "app-pass"):
        self.username = username
        self.password = password
        self.calendars: dict[str, FakeCalendar] = {}
        self.requests: list[tuple[str, str]] = []
        self.omit_calendar_data = False

    def add_calendar(self, slug: str, name: str, **kwargs) -> FakeCalendar:
        cal = FakeCalendar(path=f"{HOME}{slug}/", name=name, **kwargs)
        self.calendars[cal.path] = cal
        return cal

    def add_event(self, cal: FakeCalendar, filename: str, data: str) -> str:
        href = cal.path + filename
        cal.events[href] = (self._etag(data), data)
        return href

    @staticmethod
    def _etag(data: str) -> str:
        return '"' + hashlib.md5(data.encode()).hexdigest() + '"'

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    # ------------------------------------------------------------------

    def _authorized(self, request: httpx.Request) -> bool:
        header = request.headers.get("Authorization", "")
        if not header.startswith("Basic "):
            return False
        user, _, pw = base64.b64decode(header[6:]).decode().partition(":")
        return user == self.username and pw == self.password

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = unquote(urlsplit(str(request.url)).path)
        self.requests.append((request.method, path))
        if not self._authorized(request):
            return httpx.Response(401, headers={"WWW-Authenticate": 'Basic realm="naver"'})
        method = request.method
        if method == "PROPFIND":
            return self._propfind(path, request)
        if method == "REPORT":
            return self._report(path, request)
        if method == "GET":
            return self._get(path)
        if method == "PUT":
            return self._put(path, request)
        if method == "DELETE":
            return self._delete(path, request)
        return httpx.Response(405)

    def _multistatus(self, responses: list[ET.Element]) -> httpx.Response:
        root = ET.Element(f"{{{D}}}multistatus")
        root.extend(responses)
        return httpx.Response(207, content=ET.tostring(root), headers={"Content-Type": "application/xml"})

    @staticmethod
    def _response(href: str, props: list[ET.Element]) -> ET.Element:
        resp = ET.Element(f"{{{D}}}response")
        ET.SubElement(resp, f"{{{D}}}href").text = href
        propstat = ET.SubElement(resp, f"{{{D}}}propstat")
        prop = ET.SubElement(propstat, f"{{{D}}}prop")
        prop.extend(props)
        ET.SubElement(propstat, f"{{{D}}}status").text = "HTTP/1.1 200 OK"
        return resp

    @staticmethod
    def _el(tag: str, text: str | None = None, children: list[ET.Element] | None = None, **attrs) -> ET.Element:
        el = ET.Element(tag, attrs)
        if text is not None:
            el.text = text
        if children:
            el.extend(children)
        return el

    def _href_prop(self, tag: str, href: str) -> ET.Element:
        return self._el(tag, children=[self._el(f"{{{D}}}href", href)])

    def _propfind(self, path: str, request: httpx.Request) -> httpx.Response:
        if path in ("/", "/.well-known/caldav"):
            return self._multistatus(
                [self._response(path, [self._href_prop(f"{{{D}}}current-user-principal", PRINCIPAL)])]
            )
        if path == PRINCIPAL:
            return self._multistatus([self._response(path, [self._href_prop(f"{{{C}}}calendar-home-set", HOME)])])
        if path == HOME:
            responses = [
                self._response(HOME, [self._el(f"{{{D}}}resourcetype", children=[self._el(f"{{{D}}}collection")])])
            ]
            for cal in self.calendars.values():
                privileges = [self._el(f"{{{D}}}privilege", children=[self._el(f"{{{D}}}read")])]
                if not cal.read_only:
                    privileges.append(self._el(f"{{{D}}}privilege", children=[self._el(f"{{{D}}}write")]))
                responses.append(
                    self._response(
                        cal.path,
                        [
                            self._el(
                                f"{{{D}}}resourcetype",
                                children=[self._el(f"{{{D}}}collection"), self._el(f"{{{C}}}calendar")],
                            ),
                            self._el(f"{{{D}}}displayname", cal.name),
                            self._el(f"{{{A}}}calendar-color", cal.color),
                            self._el(
                                f"{{{C}}}supported-calendar-component-set",
                                children=[self._el(f"{{{C}}}comp", name=c) for c in cal.components],
                            ),
                            self._el(f"{{{D}}}current-user-privilege-set", children=privileges),
                        ],
                    )
                )
            return self._multistatus(responses)
        return httpx.Response(404)

    def _report(self, path: str, request: httpx.Request) -> httpx.Response:
        cal = self.calendars.get(path)
        if cal is None:
            return httpx.Response(404)
        body = ET.fromstring(request.content)
        if body.tag == f"{{{C}}}calendar-multiget":
            wanted = [unquote(h.text or "") for h in body.iter(f"{{{D}}}href")]
            items = [(h, cal.events[h]) for h in wanted if h in cal.events]
            include_data = True
        else:
            items = list(cal.events.items())
            include_data = not self.omit_calendar_data
        responses = []
        for href, (etag, data) in items:
            props = [self._el(f"{{{D}}}getetag", etag)]
            if include_data:
                props.append(self._el(f"{{{C}}}calendar-data", data))
            responses.append(self._response(href, props))
        return self._multistatus(responses)

    def _find(self, path: str) -> tuple[FakeCalendar, str] | None:
        for cal in self.calendars.values():
            if path in cal.events:
                return cal, path
        return None

    def _get(self, path: str) -> httpx.Response:
        found = self._find(path)
        if not found:
            return httpx.Response(404)
        cal, href = found
        etag, data = cal.events[href]
        return httpx.Response(200, text=data, headers={"ETag": etag, "Content-Type": "text/calendar"})

    def _put(self, path: str, request: httpx.Request) -> httpx.Response:
        cal_path = path.rsplit("/", 1)[0] + "/"
        cal = self.calendars.get(cal_path)
        if cal is None:
            return httpx.Response(409)
        if cal.read_only:
            return httpx.Response(403)
        data = request.content.decode()
        exists = path in cal.events
        if request.headers.get("If-None-Match") == "*" and exists:
            return httpx.Response(412)
        if_match = request.headers.get("If-Match")
        if if_match and (not exists or cal.events[path][0] != if_match):
            return httpx.Response(412)
        etag = self._etag(data)
        cal.events[path] = (etag, data)
        return httpx.Response(204 if exists else 201, headers={"ETag": etag})

    def _delete(self, path: str, request: httpx.Request) -> httpx.Response:
        found = self._find(path)
        if not found:
            return httpx.Response(404)
        cal, href = found
        if_match = request.headers.get("If-Match")
        if if_match and cal.events[href][0] != if_match:
            return httpx.Response(412)
        del cal.events[href]
        return httpx.Response(204)
