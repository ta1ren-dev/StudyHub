"""Moodle Mobile Web Services REST client (POST-only wstoken, safe file downloads)."""

from __future__ import annotations

import hashlib
import html
import logging
import re
import time
from collections.abc import Iterable
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

from studyhub.bundler.extractors import html_to_markdown
from studyhub.logging_setup import redact_text, register_secrets
from studyhub.moodle.models import (
    MoodleAssignment,
    MoodleCourse,
    MoodleDeadlineEvent,
    MoodleIncomingItem,
    MoodleSiteInfo,
    RemoteCourseFile,
)

logger = logging.getLogger("studyhub.moodle.client")

_FORUM_DISCUSS_RE = re.compile(r"discuss\.php\?[^#]*\bd=(\d+)", re.IGNORECASE)
_FORUM_POST_ANCHOR_RE = re.compile(r"#p(\d+)", re.IGNORECASE)
_MOD_VIEW_CMID_RE = re.compile(r"/mod/[a-z0-9_]+/view\.php\?[^#]*\bid=(\d+)", re.IGNORECASE)


class MoodleAPIError(RuntimeError):
    """Raised on Moodle HTTP, transport, or web-service errors (always secret-redacted)."""


def _flatten_params(params: dict[str, Any] | None) -> dict[str, str]:
    """Flatten Python lists/dicts into Moodle PHP form-encoded keys (e.g. courseids[0]=5886)."""
    flat: dict[str, str] = {}
    if not params:
        return flat

    def _walk(prefix: str, value: Any) -> None:
        if value is None:
            return
        if isinstance(value, bool):
            flat[prefix] = "1" if value else "0"
        elif isinstance(value, (list, tuple)):
            for idx, item in enumerate(value):
                _walk(f"{prefix}[{idx}]", item)
        elif isinstance(value, dict):
            for k, v in value.items():
                _walk(f"{prefix}[{k}]", v)
        else:
            flat[prefix] = str(value)

    for key, val in params.items():
        _walk(key, val)
    return flat


def _strip_token_params(url: str) -> str:
    """Remove any existing token/wstoken query params from a fileurl before sending."""
    parts = urlsplit(url)
    filtered_q = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if k.lower() not in ("token", "wstoken")
    ]
    return urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urlencode(filtered_q), parts.fragment)
    )


def _is_moodle_json_error(response: httpx.Response) -> dict[str, Any] | None:
    ct = response.headers.get("content-type", "").lower()
    if "application/json" not in ct:
        return None
    try:
        data = response.json()
    except ValueError:
        return None
    if isinstance(data, dict) and ("exception" in data or "errorcode" in data or "error" in data):
        return data
    return None


def _matches_course_selector(
    course: MoodleCourse,
    selectors: Iterable[str | int],
    course_aliases: dict[str, str | int] | None = None,
) -> bool:
    aliases = course_aliases or {}
    expanded: list[str | int] = []
    for raw in selectors:
        expanded.append(raw)
        if isinstance(raw, str):
            for a_key, a_val in aliases.items():
                if a_key.strip().lower() == raw.strip().lower():
                    expanded.append(a_val)

    full_low = course.fullname.lower()
    short_low = course.shortname.lower()
    for sel in expanded:
        if isinstance(sel, int) and course.id == sel:
            return True
        if isinstance(sel, str):
            s = sel.strip()
            if not s:
                continue
            if s.isdigit() and course.id == int(s):
                return True
            if s.lower() in full_low or (short_low and s.lower() in short_low):
                return True
    return False


class MoodleClient:
    """POST-only Moodle Mobile Web Services REST client with redacted error handling."""

    def __init__(
        self,
        *,
        base_url: str,
        token: str,
        timeout_seconds: float = 20.0,
        max_retries: int = 2,
        client: httpx.Client | None = None,
    ) -> None:
        if not token or not token.strip():
            raise MoodleAPIError("MOODLE_TOKEN is missing. Configure it in .env.")
        self._base_url = base_url.rstrip("/")
        self._server_url = f"{self._base_url}/webservice/rest/server.php"
        self._token = token.strip()
        register_secrets([self._token])
        self._timeout = timeout_seconds
        self._max_retries = max_retries
        self._external_client = client
        self._owned_client: httpx.Client | None = None
        self._site_info_cache: MoodleSiteInfo | None = None

    def _get_client(self) -> httpx.Client:
        if self._external_client is not None:
            return self._external_client
        if self._owned_client is None:
            self._owned_client = httpx.Client(
                follow_redirects=True,
                timeout=httpx.Timeout(self._timeout, connect=min(10.0, self._timeout)),
            )
        return self._owned_client

    def close(self) -> None:
        if self._owned_client is not None:
            self._owned_client.close()
            self._owned_client = None

    def __enter__(self) -> MoodleClient:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def call(self, wsfunction: str, params: dict[str, Any] | None = None) -> Any:
        """Invoke Moodle REST API sending wstoken strictly in the HTTP POST body."""
        body: dict[str, str] = {
            "wstoken": self._token,
            "wsfunction": wsfunction,
            "moodlewsrestformat": "json",
        }
        body.update(_flatten_params(params))

        client = self._get_client()
        last_exc: Exception | None = None
        for attempt in range(self._max_retries + 1):
            try:
                response = client.post(
                    self._server_url,
                    data=body,
                    timeout=self._timeout,
                )
                response.raise_for_status()
                data = response.json()
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                last_exc = exc
                if attempt < self._max_retries:
                    time.sleep(0.5 * (attempt + 1))
                    continue
                raise MoodleAPIError(
                    f"Moodle transport error in {wsfunction}: {redact_text(str(exc))}"
                ) from exc
            except httpx.HTTPStatusError as exc:
                status = exc.response.status_code
                if status >= 500 and attempt < self._max_retries:
                    last_exc = exc
                    time.sleep(0.5 * (attempt + 1))
                    continue
                raise MoodleAPIError(
                    f"Moodle HTTP {status} in {wsfunction}: {redact_text(str(exc))}"
                ) from exc
            except ValueError as exc:
                raise MoodleAPIError(
                    f"Moodle returned invalid JSON for {wsfunction}: {redact_text(str(exc))}"
                ) from exc

            if isinstance(data, dict) and ("exception" in data or "errorcode" in data):
                err_code = data.get("errorcode") or data.get("exception")
                err_msg = redact_text(str(data.get("message") or data))
                raise MoodleAPIError(f"Moodle API error ({wsfunction}) [{err_code}]: {err_msg}")
            return data

        raise MoodleAPIError(
            f"Moodle call {wsfunction} failed: {redact_text(str(last_exc))}"
        )

    def download_file(self, fileurl: str) -> bytes:
        """Download a file from webservice/pluginfile.php using POST body `token` first.

        TSU Moodle 4.5.6 accepts POST body `token=...` on webservice/pluginfile.php so the
        secret never enters URLs; falls back to GET `?token=...` only if a server rejects POST.
        """
        clean_url = _strip_token_params(fileurl)
        client = self._get_client()

        dl_timeout = httpx.Timeout(
            max(self._timeout, 60.0), connect=min(10.0, self._timeout)
        )

        def _try_post() -> bytes | None:
            response = client.post(
                clean_url,
                data={"token": self._token},
                timeout=dl_timeout,
                follow_redirects=True,
            )
            if response.status_code == 405:
                return None
            response.raise_for_status()
            err = _is_moodle_json_error(response)
            if err is not None:
                if err.get("errorcode") in ("invalidtoken", "missingparam"):
                    return None
                raise MoodleAPIError(
                    f"Moodle file download error: {redact_text(str(err.get('error') or err))}"
                )
            return response.content

        try:
            content = _try_post()
            if content is not None:
                return content

            logger.debug("Falling back to GET token param for pluginfile download.")
            response = client.get(
                clean_url,
                params={"token": self._token},
                timeout=dl_timeout,
                follow_redirects=True,
            )
            response.raise_for_status()
            err = _is_moodle_json_error(response)
            if err is not None:
                raise MoodleAPIError(
                    f"Moodle file download error: {redact_text(str(err.get('error') or err))}"
                )
            return response.content
        except MoodleAPIError:
            raise
        except httpx.HTTPError as exc:
            raise MoodleAPIError(
                f"Failed to download Moodle file: {redact_text(str(exc))}"
            ) from exc

    def get_site_info(self, *, use_cache: bool = True) -> MoodleSiteInfo:
        if use_cache and self._site_info_cache is not None:
            return self._site_info_cache
        raw = self.call("core_webservice_get_site_info")
        funcs = [
            str(f["name"])
            for f in (raw.get("functions") or [])
            if isinstance(f, dict) and f.get("name")
        ]
        info = MoodleSiteInfo(
            userid=int(raw["userid"]),
            username=str(raw.get("username") or ""),
            fullname=str(raw.get("fullname") or ""),
            sitename=str(raw.get("sitename") or ""),
            release=str(raw.get("release") or ""),
            functions=funcs,
        )
        self._site_info_cache = info
        return info

    def get_courses(
        self,
        *,
        active_only: bool = True,
        tracked_courses: Iterable[str | int] = (),
        ignored_courses: Iterable[str | int] = (),
        course_aliases: dict[str, str | int] | None = None,
    ) -> list[MoodleCourse]:
        """Return enrolled courses filtered by active_only, tracked_courses, and ignored_courses."""
        raw_courses: list[dict[str, Any]] = []
        if active_only:
            try:
                data = self.call(
                    "core_course_get_enrolled_courses_by_timeline_classification",
                    {"classification": "inprogress"},
                )
                if isinstance(data, dict) and isinstance(data.get("courses"), list):
                    raw_courses = data["courses"]
            except MoodleAPIError as exc:
                logger.warning(
                    "Timeline classification failed (%s); falling back to all user courses.",
                    exc,
                )

        if not raw_courses:
            info = self.get_site_info()
            data = self.call("core_enrol_get_users_courses", {"userid": info.userid})
            raw_courses = data if isinstance(data, list) else []

        courses = [
            MoodleCourse(
                id=int(c["id"]),
                fullname=str(c.get("fullname") or "").strip(),
                shortname=str(c.get("shortname") or "").strip(),
                enddate=int(c.get("enddate") or 0),
                hidden=bool(c.get("hidden", False)),
                completed=c.get("completed"),
            )
            for c in raw_courses
            if isinstance(c, dict) and c.get("id") is not None
        ]

        if active_only:
            now_ts = int(time.time())
            courses = [
                c
                for c in courses
                if not c.hidden and (c.enddate == 0 or c.enddate >= now_ts)
            ]

        tracked = list(tracked_courses)
        if tracked:
            courses = [
                c for c in courses if _matches_course_selector(c, tracked, course_aliases)
            ]

        ignored = list(ignored_courses)
        if ignored:
            courses = [
                c for c in courses if not _matches_course_selector(c, ignored, course_aliases)
            ]

        courses.sort(key=lambda c: (c.fullname.lower(), c.id))
        return courses

    def resolve_course(
        self,
        query: str,
        *,
        course_aliases: dict[str, str | int] | None = None,
        active_only: bool = False,
    ) -> MoodleCourse:
        """Resolve a course by alias, numeric ID, or case-insensitive substring."""
        aliases = course_aliases or {}
        resolved_query: str | int = query.strip()
        for alias_key, alias_target in aliases.items():
            if alias_key.strip().lower() == query.strip().lower():
                resolved_query = alias_target
                break

        courses = self.get_courses(active_only=active_only)
        if isinstance(resolved_query, int) or (
            isinstance(resolved_query, str) and resolved_query.isdigit()
        ):
            target_id = int(resolved_query)
            for course in courses:
                if course.id == target_id:
                    return course
            raise MoodleAPIError(f"Course with ID {target_id} not found among enrolled courses.")

        q_low = str(resolved_query).lower()
        exact = [
            c for c in courses if c.fullname.lower() == q_low or c.shortname.lower() == q_low
        ]
        if len(exact) == 1:
            return exact[0]

        partial = [
            c for c in courses if q_low in c.fullname.lower() or q_low in c.shortname.lower()
        ]
        if len(partial) == 1:
            return partial[0]
        if len(partial) > 1:
            choices = "\n".join(f"  [{c.id}] {c.fullname}" for c in partial[:10])
            raise MoodleAPIError(
                f"Ambiguous course query {query!r} matched {len(partial)} courses:\n{choices}\n"
                "Specify a numeric ID or add an alias in config.yaml -> moodle.course_aliases."
            )
        raise MoodleAPIError(
            f"Course {query!r} not found. Run `studyhub fetch --list-courses` to see available IDs."
        )

    def get_course_contents(self, course_id: int) -> list[dict[str, Any]]:
        data = self.call("core_course_get_contents", {"courseid": course_id})
        return data if isinstance(data, list) else []

    def get_assignments(self, course_ids: list[int]) -> list[MoodleAssignment]:
        if not course_ids:
            return []
        data = self.call("mod_assign_get_assignments", {"courseids": course_ids})
        results: list[MoodleAssignment] = []
        for course_block in (data.get("courses") or []) if isinstance(data, dict) else []:
            cid = int(course_block["id"])
            cname = str(course_block.get("fullname") or "").strip()
            for assign in course_block.get("assignments") or []:
                cmid = int(assign.get("cmid") or assign.get("id"))
                aname = str(assign.get("name") or "").strip()
                attachments: list[RemoteCourseFile] = []
                for att in assign.get("introattachments") or []:
                    if not isinstance(att, dict) or not att.get("fileurl"):
                        continue
                    attachments.append(
                        RemoteCourseFile(
                            course_id=cid,
                            module_id=cmid,
                            module_type="assign",
                            module_name=aname,
                            section_name="",
                            filename=str(att.get("filename") or "attachment").strip(),
                            filepath=str(att.get("filepath") or "/"),
                            fileurl=str(att["fileurl"]),
                            filesize=int(att.get("filesize") or 0),
                            timemodified=int(att.get("timemodified") or 0),
                            mimetype=str(att.get("mimetype") or ""),
                        )
                    )
                results.append(
                    MoodleAssignment(
                        id=int(assign["id"]),
                        cmid=cmid,
                        course_id=cid,
                        course_name=cname,
                        name=aname,
                        intro_html=str(assign.get("intro") or ""),
                        duedate=int(assign.get("duedate") or 0),
                        cutoffdate=int(assign.get("cutoffdate") or 0),
                        timemodified=int(assign.get("timemodified") or 0),
                        introattachments=attachments,
                    )
                )
        return results

    def get_pages(self, course_ids: list[int]) -> list[dict[str, Any]]:
        if not course_ids:
            return []
        data = self.call("mod_page_get_pages_by_courses", {"courseids": course_ids})
        pages = data.get("pages") if isinstance(data, dict) else []
        return pages if isinstance(pages, list) else []

    def get_forums_by_courses(self, course_ids: list[int]) -> list[dict[str, Any]]:
        if not course_ids:
            return []
        data = self.call("mod_forum_get_forums_by_courses", {"courseids": course_ids})
        return data if isinstance(data, list) else []

    def get_forum_discussions(
        self,
        forum_id: int,
        *,
        perpage: int = 10,
    ) -> list[dict[str, Any]]:
        data = self.call(
            "mod_forum_get_forum_discussions",
            {"forumid": forum_id, "page": 0, "perpage": perpage},
        )
        discs = data.get("discussions") if isinstance(data, dict) else []
        return discs if isinstance(discs, list) else []

    def get_popup_notifications(self, *, limit: int = 30) -> list[dict[str, Any]]:
        info = self.get_site_info()
        data = self.call(
            "message_popup_get_popup_notifications",
            {"useridto": info.userid, "limit": limit, "offset": 0},
        )
        notifs = data.get("notifications") if isinstance(data, dict) else []
        return notifs if isinstance(notifs, list) else []

    def get_conversations(self, *, limit: int = 20) -> list[dict[str, Any]]:
        info = self.get_site_info()
        data = self.call(
            "core_message_get_conversations",
            {"userid": info.userid, "limitnum": limit, "limitfrom": 0},
        )
        convs = data.get("conversations") if isinstance(data, dict) else []
        return convs if isinstance(convs, list) else []

    def get_upcoming_deadlines(
        self,
        *,
        days_ahead: int = 7,
        include_overdue_days: int = 1,
        now_ts: int | None = None,
    ) -> list[MoodleDeadlineEvent]:
        """Fetch upcoming and recently overdue Moodle calendar action events."""
        ts = now_ts if now_ts is not None else int(time.time())
        data = self.call(
            "core_calendar_get_action_events_by_timesort",
            {
                "timesortfrom": ts - include_overdue_days * 86400,
                "timesortto": ts + days_ahead * 86400,
                "limitnum": 50,
            },
        )
        raw_events = data.get("events") if isinstance(data, dict) else []
        events: list[MoodleDeadlineEvent] = []
        for ev in raw_events if isinstance(raw_events, list) else []:
            if not isinstance(ev, dict) or ev.get("id") is None:
                continue
            course_obj = ev.get("course") if isinstance(ev.get("course"), dict) else {}
            url_str = str(ev.get("url") or "").strip() or None
            inst_raw = ev.get("instance")
            inst_id = int(inst_raw) if inst_raw is not None else None
            cmid_raw = ev.get("cmid")
            cmid_val = int(cmid_raw) if cmid_raw is not None else None
            if cmid_val is None and url_str:
                cm_match = _MOD_VIEW_CMID_RE.search(url_str)
                if cm_match:
                    cmid_val = int(cm_match.group(1))
            events.append(
                MoodleDeadlineEvent(
                    id=int(ev["id"]),
                    name=html.unescape(str(ev.get("name") or "")).strip(),
                    course_id=int(course_obj["id"]) if course_obj.get("id") is not None else None,
                    course_name=html.unescape(str(course_obj.get("fullname") or "")).strip(),
                    due_timestamp=int(ev.get("timesort") or ev.get("timestart") or 0),
                    modulename=str(ev.get("modulename") or "").strip(),
                    instance=inst_id,
                    cmid=cmid_val,
                    overdue=bool(ev.get("overdue", False)),
                    url=url_str,
                )
            )
        events.sort(key=lambda e: (e.due_timestamp, e.id))
        return events

    def fetch_incoming_items(
        self,
        courses: list[MoodleCourse],
        *,
        forum_limit: int = 5,
        dm_limit: int = 20,
        notif_limit: int = 30,
    ) -> list[MoodleIncomingItem]:
        """Collect HTML-cleaned, cross-source deduplicated items from forums, DMs, and popups."""
        info = self.get_site_info()
        my_uid = info.userid
        course_name_by_id = {c.id: c.fullname for c in courses}

        items: list[MoodleIncomingItem] = []
        seen_canonical_refs: set[str] = set()
        seen_content_fps: set[str] = set()

        def _content_fp(subject: str, text: str) -> str:
            norm = re.sub(r"\s+", " ", f"{subject} {text[:240]}").strip().lower()
            return hashlib.sha1(norm.encode("utf-8")).hexdigest()[:16]

        # 1. Course forums (authoritative source for course announcements)
        course_ids = [c.id for c in courses]
        if course_ids:
            try:
                forums = self.get_forums_by_courses(course_ids)
            except MoodleAPIError as exc:
                logger.warning("Failed to fetch forums: %s", exc)
                forums = []

            for forum in forums:
                if not isinstance(forum, dict) or forum.get("id") is None:
                    continue
                fid = int(forum["id"])
                cid = int(forum.get("course") or 0) or None
                cname = course_name_by_id.get(cid or -1, str(forum.get("name") or ""))
                try:
                    discs = self.get_forum_discussions(fid, perpage=forum_limit)
                except MoodleAPIError as exc:
                    logger.warning("Failed to fetch discussions for forum %s: %s", fid, exc)
                    continue

                for disc in discs:
                    if not isinstance(disc, dict):
                        continue
                    post_id = disc.get("id")
                    disc_id = disc.get("discussion") or post_id
                    if post_id is None:
                        continue
                    subject = str(disc.get("subject") or "").replace("\xa0", " ").strip()
                    clean_body = html_to_markdown(str(disc.get("message") or ""))
                    if not subject and not clean_body:
                        continue
                    ref_disc = f"forum_disc:{int(disc_id)}"
                    ref_post = f"forum_post:{int(post_id)}"
                    seen_canonical_refs.add(ref_disc)
                    seen_canonical_refs.add(ref_post)
                    seen_content_fps.add(_content_fp(subject, clean_body))

                    items.append(
                        MoodleIncomingItem(
                            id=ref_post,
                            source_kind="forum",
                            course_id=cid,
                            course_name=cname,
                            author=str(disc.get("userfullname") or "").strip(),
                            subject=subject,
                            text=clean_body or subject,
                            timestamp=int(disc.get("timemodified") or disc.get("created") or 0),
                            url=f"{self._base_url}/mod/forum/discuss.php?d={int(disc_id)}",
                            canonical_ref=ref_disc,
                            event_type="forum_post",
                            discussion_id=int(disc_id),
                        )
                    )

        # 2. Direct messages / conversations (where TSU teachers frequently send exam/credit news)
        try:
            convs = self.get_conversations(limit=dm_limit)
        except MoodleAPIError as exc:
            logger.warning("Failed to fetch Moodle conversations: %s", exc)
            convs = []

        for conv in convs:
            if not isinstance(conv, dict):
                continue
            members_map = {
                int(m["id"]): str(m.get("fullname") or "").strip()
                for m in (conv.get("members") or [])
                if isinstance(m, dict) and m.get("id") is not None
            }
            for msg in conv.get("messages") or []:
                if not isinstance(msg, dict) or msg.get("id") is None:
                    continue
                sender_id = int(msg.get("useridfrom") or 0)
                if sender_id == my_uid:
                    continue
                clean_body = html_to_markdown(str(msg.get("text") or ""))
                if not clean_body:
                    continue
                author = members_map.get(sender_id, "")
                conv_name = str(conv.get("name") or "").strip()
                subject = conv_name or (f"Сообщение от {author}" if author else "Личное сообщение")
                seen_content_fps.add(_content_fp(subject, clean_body))
                items.append(
                    MoodleIncomingItem(
                        id=f"dm:{int(msg['id'])}",
                        source_kind="dm",
                        author=author,
                        subject=subject,
                        text=clean_body,
                        timestamp=int(msg.get("timecreated") or 0),
                        url=f"{self._base_url}/message/index.php",
                        event_type="instantmessage",
                    )
                )

        # 3. Popup notifications (deduplicated against forums, DMs, and repeated page-update bursts)
        try:
            notifs = self.get_popup_notifications(limit=notif_limit)
        except MoodleAPIError as exc:
            logger.warning("Failed to fetch Moodle popup notifications: %s", exc)
            notifs = []

        seen_content_update_urls: set[str] = set()
        for notif in notifs:
            if not isinstance(notif, dict) or notif.get("id") is None:
                continue
            component = str(notif.get("component") or "").lower()
            eventtype = str(notif.get("eventtype") or "").lower()
            contexturl = str(notif.get("contexturl") or "").strip()

            # Drop DM notifications — core_message_get_conversations already fetched the full DM.
            if eventtype in ("instantmessage", "messagecontactrequests"):
                continue

            # Parse canonical forum reference from contexturl to prevent forum+popup duplicates.
            canonical_ref: str | None = None
            if component == "mod_forum" or "mod/forum/discuss.php" in contexturl:
                post_m = _FORUM_POST_ANCHOR_RE.search(contexturl)
                disc_m = _FORUM_DISCUSS_RE.search(contexturl)
                if post_m:
                    ref_p = f"forum_post:{int(post_m.group(1))}"
                    if ref_p in seen_canonical_refs:
                        continue
                    canonical_ref = ref_p
                if disc_m:
                    ref_d = f"forum_disc:{int(disc_m.group(1))}"
                    if ref_d in seen_canonical_refs:
                        continue
                    canonical_ref = canonical_ref or ref_d

            # Collapse rapid-fire Moodle `coursecontentupdated` bursts for the same page/module URL.
            if eventtype == "coursecontentupdated" and contexturl:
                if contexturl in seen_content_update_urls:
                    continue
                seen_content_update_urls.add(contexturl)

            subject = str(notif.get("subject") or "").strip()
            raw_body = (
                str(notif.get("fullmessagehtml") or "")
                or str(notif.get("fullmessage") or "")
                or str(notif.get("smallmessage") or "")
            )
            clean_body = html_to_markdown(raw_body) if "<" in raw_body else raw_body.strip()
            if not subject and not clean_body:
                continue

            fp = _content_fp(subject, clean_body)
            if fp in seen_content_fps:
                continue
            seen_content_fps.add(fp)

            items.append(
                MoodleIncomingItem(
                    id=f"notif:{int(notif['id'])}",
                    source_kind="notification",
                    subject=subject,
                    text=clean_body or subject,
                    timestamp=int(notif.get("timecreated") or 0),
                    url=contexturl or None,
                    canonical_ref=canonical_ref,
                    event_type=eventtype,
                )
            )

        items.sort(key=lambda it: (it.timestamp, it.id))
        return items
