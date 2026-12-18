"""HTTP client for the JobStreet Indonesia web API.

JobStreet is powered by SEEK. The site's own search endpoint is a free,
keyless JSON API. It is unofficial: it can change, rate-limit, or start
requiring a browser challenge at any time.

Uses a real headless browser (Playwright) so requests carry a genuine browser
fingerprint and can pass Cloudflare challenges that block plain HTTP clients.
"""

from __future__ import annotations

import logging
import os
import random
import shutil
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from .models import Job, SearchPage
from .parsing import parse_job_detail

log = logging.getLogger(__name__)

BASE_URL = "https://id.jobstreet.com"
SEARCH_PATH = "/api/jobsearch/v5/search"
MAX_PAGE_SIZE = 100
# Transient HTTP statuses worth retrying with backoff (matches _request()).
RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})

# The API silently ignores unknown sortmode/daterange values, which used to
# make searches return loosely-matched jobs of any age. Only these are valid:
SUPPORTED_DATERANGES = (1, 3, 7, 31)
SORT_MODES = {
    "relevance": "KeywordRelevance",
    "keywordrelevance": "KeywordRelevance",
    "listeddate": "ListedDate",
    "date": "ListedDate",
    "listingsage": "ListedDate",
}

_BROWSER_CANDIDATES = (
    "google-chrome-stable",
    "google-chrome",
    "chromium-browser",
    "chromium",
    "/usr/bin/google-chrome-stable",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
)


def normalize_sort(sort: str | None) -> str | None:
    """Map human sort names to the API's sortmode values."""
    if not sort:
        return None
    return SORT_MODES.get(sort.strip().lower(), sort.strip())


def normalize_daterange(days: int | None) -> int | None:
    """Clamp a max-age in days to the closest supported daterange filter."""
    if days is None or days <= 0:
        return None
    for supported in SUPPORTED_DATERANGES:
        if days <= supported:
            return supported
    return SUPPORTED_DATERANGES[-1]


def _join_list(values: list[Any]) -> str:
    seen: list[str] = []
    for value in values:
        text = str(value).strip()
        if text and text not in seen:
            seen.append(text)
    return ", ".join(seen)


class JobStreetError(RuntimeError):
    pass


class BlockedError(JobStreetError):
    pass


class ApiError(JobStreetError):
    pass


@dataclass
class _Response:
    status_code: int
    headers: dict[str, str]
    text: str
    _json: Any = None

    def json(self) -> Any:
        if self._json is not None:
            return self._json
        import json as _json

        return _json.loads(self.text)


def _find_browser_executable() -> str | None:
    configured = os.environ.get("JOBSTREETRACER_BROWSER")
    if configured:
        return configured
    for candidate in _BROWSER_CANDIDATES:
        path = shutil.which(candidate) if not os.path.isabs(candidate) else candidate
        if path and os.path.exists(path):
            return path
    return None


def _find_xvfb() -> str | None:
    return shutil.which("Xvfb")


def _screen_resolution() -> str:
    """Best-effort primary screen resolution, fallback to 1920x1080."""
    try:
        out = subprocess.check_output(
            ["xrandr"], text=True, stderr=subprocess.DEVNULL, timeout=5
        )
        for line in out.splitlines():
            if "*" in line:
                # e.g. "   1920x1080     60.00*+  59.96"
                token = line.split()[0]
                if "x" in token:
                    return token
    except Exception:
        pass
    return "1920x1080"


def _free_display() -> str:
    for n in range(99, 120):
        lock = Path(f"/tmp/.X{n}-lock")
        sock = Path(f"/tmp/.X11-unix/X{n}")
        if not lock.exists() and not sock.exists():
            return f":{n}"
    return ":99"


class JobStreetClient:
    def __init__(
        self,
        *,
        base_url: str = BASE_URL,
        locale: str = "en-ID",
        site_key: str = "ID-Main",
        delay_seconds: float = 1.0,
        timeout: float = 30.0,
        max_retries: int = 4,
        browser_executable: str | None = None,
        headless: bool | None = None,
        user_data_dir: str | os.PathLike[str] | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.locale = locale
        self.site_key = site_key
        self.delay_seconds = max(0.0, delay_seconds)
        self.timeout = timeout
        self.max_retries = max(1, max_retries)
        self.browser_executable = browser_executable
        env_headless = os.environ.get("JOBSTREETRACER_HEADLESS")
        if headless is not None:
            self.headless = headless
        elif env_headless is not None:
            self.headless = env_headless.strip().lower() in {"1", "true", "yes"}
        else:
            # Headless Chrome is often fingerprinted by Cloudflare; prefer a
            # headed browser when a display is available or can be virtualized.
            self.headless = not bool(
                os.environ.get("DISPLAY")
                or os.environ.get("WAYLAND_DISPLAY")
                or _find_xvfb()
            )
        env_profile = os.environ.get("JOBSTREETRACER_BROWSER_PROFILE")
        if user_data_dir is not None:
            self.user_data_dir = str(user_data_dir)
        elif env_profile:
            self.user_data_dir = env_profile
        else:
            self.user_data_dir = str(
                Path.home() / ".local" / "share" / "jobstreetracer" / "browser-profile"
            )
        self._real_display = os.environ.get("DISPLAY")
        self._real_wayland = os.environ.get("WAYLAND_DISPLAY")
        env_vd = os.environ.get("JOBSTREETRACER_VIRTUAL_DISPLAY")
        if env_vd is not None:
            self._prefer_virtual = env_vd.strip().lower() in {"1", "true", "yes"}
        else:
            # Prefer Xvfb-backed headed browser to avoid CF fingerprinting and
            # keep scraping off the user's desktop; fall back to real display.
            self._prefer_virtual = bool(_find_xvfb())
        self._xvfb_proc: subprocess.Popen[bytes] | None = None
        self._virtual_display: str | None = None
        self._last_request = 0.0
        # Set once a captcha handoff has been attempted for the current
        # operation; guards the warm-up <-> handoff <-> ensure-browser cycle
        # against unbounded recursion/restarts.
        self._handoff_active = False
        self._pw = None
        self._browser = None
        self._context = None
        self._page = None

    # -- lifecycle -----------------------------------------------------
    def _start_xvfb(self) -> str | None:
        if self._xvfb_proc is not None and self._virtual_display:
            return self._virtual_display
        xvfb = _find_xvfb()
        if not xvfb:
            log.warning("Xvfb not found; cannot create virtual display")
            return None
        resolution = _screen_resolution()
        display = _free_display()
        cmd = [xvfb, display, "-screen", "0", f"{resolution}x24", "-nolisten", "tcp"]
        try:
            self._xvfb_proc = subprocess.Popen(
                cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
            time.sleep(0.5)
            if self._xvfb_proc.poll() is not None:
                log.warning("Xvfb exited immediately on %s", display)
                self._xvfb_proc = None
                return None
            self._virtual_display = display
            log.info("started Xvfb on %s (%s)", display, resolution)
            return display
        except Exception as exc:
            log.warning("failed to start Xvfb: %s", exc)
            self._xvfb_proc = None
            self._virtual_display = None
            return None

    def _stop_xvfb(self) -> None:
        proc = self._xvfb_proc
        self._xvfb_proc = None
        self._virtual_display = None
        if proc is None:
            return
        try:
            proc.send_signal(signal.SIGTERM)
            proc.wait(timeout=3)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def _browser_env(self, *, visible: bool = False) -> dict[str, str] | None:
        env = os.environ.copy()
        if visible or not self._prefer_virtual:
            # Use real display if available.
            if self._real_display:
                env["DISPLAY"] = self._real_display
            if self._real_wayland:
                env["WAYLAND_DISPLAY"] = self._real_wayland
            return env
        display = self._start_xvfb()
        if not display:
            # Fallback to real display if available.
            if self._real_display or self._real_wayland:
                return None
            return None
        env["DISPLAY"] = display
        env.pop("WAYLAND_DISPLAY", None)
        return env

    def _ensure_browser(self, *, visible: bool = False, warm_up: bool = True):
        if self._context is not None:
            return self._context
        from playwright.sync_api import sync_playwright

        executable = self.browser_executable or _find_browser_executable()
        self._pw = sync_playwright().start()
        profile_dir = Path(self.user_data_dir)
        profile_dir.mkdir(parents=True, exist_ok=True)
        browser_env = self._browser_env(visible=visible)
        args = [
            "--disable-blink-features=AutomationControlled",
            "--no-first-run",
            "--no-default-browser-check",
        ]
        # When running on Xvfb (no Wayland compositor), force X11 backend.
        if browser_env is not None and not browser_env.get("WAYLAND_DISPLAY"):
            if self._virtual_display and browser_env.get("DISPLAY") == self._virtual_display:
                args.append("--ozone-platform=x11")
        launch_args: dict[str, Any] = {
            # A visible captcha handoff must be interactive on the real display;
            # a forced-headless launch would be invisible and time out anyway.
            "headless": False if visible else self.headless,
            "locale": self.locale,
            "extra_http_headers": {
                "Accept-Language": "en-ID,en;q=0.9,id;q=0.8",
            },
            "args": args,
        }
        if browser_env is not None:
            launch_args["env"] = browser_env
        if executable:
            launch_args["executable_path"] = executable
        try:
            try:
                self._context = self._pw.chromium.launch_persistent_context(
                    str(profile_dir), **launch_args
                )
            except Exception:
                # Fall back to Playwright-managed chromium if system browser failed.
                if "executable_path" not in launch_args:
                    raise
                log.warning(
                    "failed to launch %s, falling back to playwright chromium",
                    executable,
                )
                launch_args.pop("executable_path", None)
                self._context = self._pw.chromium.launch_persistent_context(
                    str(profile_dir), **launch_args
                )
        except Exception:
            # Never leak the driver process: stop it so the next
            # _ensure_browser() call starts a clean one.
            try:
                self._pw.stop()
            except Exception:
                pass
            self._pw = None
            raise
        self._browser = self._context.browser
        # Stealth: hide webdriver flag.
        self._context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
        )
        self._page = self._context.pages[0] if self._context.pages else self._context.new_page()
        if warm_up:
            self._warm_up()
        return self._context

    def _close_browser(self) -> None:
        for attr in ("_page", "_context", "_browser"):
            obj = getattr(self, attr)
            if obj is not None:
                try:
                    obj.close()
                except Exception:
                    pass
                setattr(self, attr, None)
        if self._pw is not None:
            try:
                self._pw.stop()
            except Exception:
                pass
            self._pw = None

    def close(self) -> None:
        self._close_browser()
        self._stop_xvfb()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # -- low level -----------------------------------------------------
    def _throttle(self) -> None:
        if self.delay_seconds <= 0:
            return
        wait = self.delay_seconds - (time.monotonic() - self._last_request)
        if wait > 0:
            time.sleep(wait)

    def _is_challenged(self, page=None) -> bool:
        page = page or self._page
        if page is None:
            return False
        try:
            title = (page.title() or "").strip().lower()
            if "just a moment" in title or "attention required" in title:
                return True
            # Common CF turnstile / challenge markers in DOM.
            return bool(
                page.evaluate(
                    """() => !!(
                        document.querySelector('iframe[src*="challenges.cloudflare.com"]') ||
                        document.querySelector('input[name="cf-turnstile-response"]') ||
                        document.querySelector('#challenge-running, #challenge-form')
                    )"""
                )
            )
        except Exception:
            return False

    def _handoff_for_captcha(self, url: str) -> bool:
        """Close virtual browser, open on real display for human solve, then return."""
        if self._handoff_active:
            # Already handing off further up the stack, or a handoff was
            # already attempted for this operation; never recurse into
            # another one.
            log.warning("captcha handoff already attempted; not retrying")
            return False
        if not (self._real_display or self._real_wayland):
            log.error("captcha/challenge requires a visible display, but none is available")
            return False
        self._handoff_active = True
        log.warning(
            "Cloudflare challenge needs human attention; opening browser on visible display: %s",
            url,
        )
        self._close_browser()
        try:
            # Skip warm-up here: the handoff navigates the page itself, and a
            # nested warm-up would re-enter the handoff/captcha cycle.
            self._ensure_browser(visible=True, warm_up=False)
            page = self._page
            if page is None:
                return False
            page.goto(url, wait_until="domcontentloaded", timeout=int(self.timeout * 1000))
            # Wait up to 5 minutes for the user to solve.
            for _ in range(300):
                try:
                    if not self._is_challenged(page):
                        log.info("challenge cleared on visible display")
                        page.wait_for_timeout(1000)
                        return True
                except Exception:
                    # Page/browser may have been closed by user.
                    break
                try:
                    page.wait_for_timeout(1000)
                except Exception:
                    break
            log.warning("challenge was not cleared within the handoff timeout")
            return False
        finally:
            self._close_browser()

    def _warm_up(self) -> None:
        """Visit a normal page so the browser has cookies/challenge clearance."""
        page = self._page
        if page is None:
            return
        try:
            page.goto(
                f"{self.base_url}/id/jobs",
                wait_until="domcontentloaded",
                timeout=int(self.timeout * 1000),
            )
            # Give Cloudflare/challenge scripts time to settle or be solved.
            for _ in range(20):
                if not self._is_challenged(page):
                    break
                page.wait_for_timeout(1000)
            if self._is_challenged(page):
                solved = self._handoff_for_captcha(f"{self.base_url}/id/jobs")
                # Handoff closes the browser; restart without re-warmup to avoid
                # recursion when the challenge was not solved.
                self._ensure_browser(warm_up=False)
                if not solved:
                    log.warning("challenge handoff did not clear; continuing without warm-up")
        except Exception as exc:  # pragma: no cover - best effort only
            log.debug("warm-up failed: %s", exc)
            # If the browser was closed mid-handoff, make sure callers can recover.
            if self._context is None:
                try:
                    self._ensure_browser(warm_up=False)
                except Exception:
                    pass

    def _request(
        self,
        method: str,
        url: str,
        *,
        accept: str = "application/json",
        referer: str | None = None,
        params: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> _Response:
        context = self._ensure_browser()
        headers = {"Accept": accept}
        if referer:
            headers["Referer"] = referer

        last_error: Exception | None = None
        for attempt in range(1, self.max_retries + 1):
            self._throttle()
            context = self._ensure_browser()
            try:
                response = context.request.fetch(
                    url,
                    method=method.upper(),
                    params=params,
                    headers=headers,
                    timeout=int(self.timeout * 1000),
                )
            except Exception as exc:
                last_error = exc
                log.warning("request error (%s/%s): %s", attempt, self.max_retries, exc)
                if attempt == self.max_retries:
                    break
                # Browser/context may have been closed by a handoff; refresh.
                try:
                    self._close_browser()
                    context = self._ensure_browser()
                except Exception:
                    pass
                time.sleep(min(2 ** attempt + random.random(), 30))
                continue

            self._last_request = time.monotonic()
            status = response.status
            resp_headers = {k.lower(): v for k, v in response.headers.items()}
            body = response.text()
            challenged = status == 403 or resp_headers.get("cf-mitigated") == "challenge"
            if not challenged and status not in RETRYABLE_STATUS:
                if status >= 400:
                    raise ApiError(f"HTTP {status} for {url}")
                return _Response(status_code=status, headers=resp_headers, text=body)

            last_error = (
                BlockedError(f"HTTP {status} challenge for {url}")
                if challenged
                else ApiError(f"HTTP {status} for {url}")
            )
            log.warning(
                "blocked/server error (%s/%s): %s",
                attempt,
                self.max_retries,
                last_error,
            )
            if attempt == self.max_retries:
                break
            if challenged:
                self._warm_up()
                context = self._ensure_browser()
            retry_after = resp_headers.get("retry-after")
            if retry_after and str(retry_after).isdigit():
                time.sleep(min(int(retry_after), 30))
            else:
                time.sleep(min(2 ** attempt + random.random(), 30))

        raise BlockedError(str(last_error)) if isinstance(
            last_error, BlockedError
        ) else JobStreetError(str(last_error))

    # -- public API ----------------------------------------------------
    def search(
        self,
        keywords: str = "",
        *,
        where: str | None = None,
        page: int = 1,
        page_size: int = 30,
        sort: str | None = "Relevance",
        daterange: int | None = None,
        worktype: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> SearchPage:
        """Search via the real browser-rendered search page.

        The JSON API endpoint is aggressively Cloudflare-protected; the HTML
        search page renders the same results in the DOM for a real browser.
        """
        page_size = max(1, min(int(page_size), MAX_PAGE_SIZE))
        page_num = max(1, int(page))
        params: dict[str, Any] = {}
        if keywords:
            params["keywords"] = keywords
        if where:
            params["where"] = where
        sortmode = normalize_sort(sort)
        if sortmode:
            params["sortmode"] = sortmode
        dr = normalize_daterange(daterange) if daterange else None
        if dr:
            params["daterange"] = dr
        if worktype:
            params["worktype"] = worktype
        if page_num > 1:
            params["page"] = page_num
        if extra:
            params.update(extra)

        from urllib.parse import urlencode

        search_url = f"{self.base_url}/id/jobs"
        if params:
            search_url = f"{search_url}?{urlencode(params)}"

        # One captcha-handoff attempt per search; reset the guard here so
        # later searches can hand off again.
        self._handoff_active = False
        self._ensure_browser()
        self._throttle()
        page_obj = self._page
        if page_obj is None:
            raise JobStreetError("browser page not available")

        last_error: Exception | None = None
        solved_handoff = False
        for attempt in range(1, self.max_retries + 1):
            try:
                resp = page_obj.goto(
                    search_url,
                    wait_until="domcontentloaded",
                    timeout=int(self.timeout * 1000),
                )
                page_obj.wait_for_timeout(2500)
                self._last_request = time.monotonic()
                status = resp.status if resp else 0
                title = (page_obj.title() or "").lower()
                challenged = status == 403 or "just a moment" in title or "attention required" in title
                if challenged:
                    last_error = BlockedError(f"HTTP {status} challenge for {search_url}")
                    log.warning("blocked/server error (%s/%s): %s", attempt, self.max_retries, last_error)
                    solved_handoff = self._handoff_for_captcha(search_url)
                    if not solved_handoff:
                        self._warm_up()
                    self._ensure_browser()
                    page_obj = self._page
                    if page_obj is None or attempt == self.max_retries:
                        break
                    time.sleep(min(2 ** attempt + random.random(), 30))
                    continue
                if status >= 400:
                    if status in RETRYABLE_STATUS:
                        last_error = ApiError(f"HTTP {status} for {search_url}")
                        log.warning(
                            "retryable status (%s/%s): %s",
                            attempt,
                            self.max_retries,
                            last_error,
                        )
                        if attempt == self.max_retries:
                            break
                        retry_after = resp.header_value("retry-after") if resp else None
                        if retry_after and retry_after.isdigit():
                            time.sleep(min(int(retry_after), 30))
                        else:
                            time.sleep(min(2 ** attempt + random.random(), 30))
                        continue
                    raise ApiError(f"HTTP {status} for {search_url}")
                last_error = None
                break
            except (BlockedError, ApiError):
                raise
            except Exception as exc:
                last_error = exc
                log.warning("request error (%s/%s): %s", attempt, self.max_retries, exc)
                if attempt == self.max_retries:
                    break
                # The page/context may have crashed or been closed; refresh the
                # browser so the next attempt uses a live page, like
                # _request()/get_detail() do.
                try:
                    self._close_browser()
                    self._ensure_browser()
                    page_obj = self._page
                except Exception:
                    pass
                time.sleep(min(2 ** attempt + random.random(), 30))
        if solved_handoff and isinstance(last_error, BlockedError) and page_obj is not None:
            # The human solved the challenge on the final attempt; give the
            # recovered session one last navigation before failing.
            log.info("challenge solved after handoff; retrying navigation")
            try:
                resp = page_obj.goto(
                    search_url,
                    wait_until="domcontentloaded",
                    timeout=int(self.timeout * 1000),
                )
                page_obj.wait_for_timeout(2500)
                self._last_request = time.monotonic()
                status = resp.status if resp else 0
                title = (page_obj.title() or "").lower()
                challenged = (
                    status == 403
                    or "just a moment" in title
                    or "attention required" in title
                )
                if not challenged and status < 400:
                    last_error = None
            except Exception:
                pass

        if last_error is not None:
            if isinstance(last_error, BlockedError):
                raise last_error
            raise JobStreetError(str(last_error))

        jobs, total = self._extract_search_page(page_obj)
        return SearchPage(
            jobs=jobs,
            total_count=total,
            page=page_num,
            page_size=len(jobs) or page_size,
            raw={"source": "dom", "url": search_url},
        )

    def _extract_search_page(self, page_obj) -> tuple[list[Job], int]:
        data = page_obj.evaluate(
            """() => {
            const text = (el, sel) => el.querySelector(sel)?.textContent?.trim() || '';
            const attr = (el, sel, a) => el.querySelector(sel)?.getAttribute(a) || '';
            const all = (el, sel) => Array.from(el.querySelectorAll(sel)).map(e=>e.textContent.trim()).filter(Boolean);
            const cards = Array.from(document.querySelectorAll('[data-testid="job-card"]'));
            const jobs = cards.map(card => ({
                id: card.getAttribute('data-job-id') || '',
                title: text(card, '[data-automation="jobTitle"]'),
                company: text(card, '[data-automation="jobCompany"]'),
                location: all(card, '[data-automation="jobLocation"]'),
                salary: text(card, '[data-automation="jobSalary"]'),
                listingDate: text(card, '[data-automation="jobListingDate"]'),
                shortDesc: text(card, '[data-automation="jobShortDescription"]'),
                href: attr(card, 'a[data-automation="jobTitle"]', 'href') || attr(card, 'a[href*="/job/"]','href'),
                workTypes: all(card, '[data-automation="jobWorkType"]'),
            }));
            let total = 0;
            const countEl = document.querySelector('[data-automation="totalJobsMessage"]');
            if (countEl) {
                const m = countEl.textContent.match(/([\\d,.]+)/g);
                if (m) { const n = parseInt(m[m.length-1].replace(/[,.]/g,''), 10); if (!isNaN(n)) total = n; }
            }
            if (!total) {
                // fallback: look for "X jobs" patterns
                const body = document.body?.innerText || '';
                const m = body.match(/(\\d[\\d,.]*)\\s*(?:jobs|lowongan|pekerjaan)/i);
                if (m) total = parseInt(m[1].replace(/[,.]/g,''), 10) || 0;
            }
            return {jobs, total};
        }"""
        )
        jobs: list[Job] = []
        for item in data.get("jobs") or []:
            job_id = str(item.get("id") or "").strip()
            if not job_id:
                continue
            href = str(item.get("href") or "")
            if href.startswith("/"):
                href = f"{self.base_url}{href}"
            jobs.append(
                Job(
                    id=job_id,
                    title=str(item.get("title") or "").strip(),
                    company=str(item.get("company") or "").strip(),
                    location=_join_list(item.get("location") or []),
                    salary=str(item.get("salary") or "").strip(),
                    listing_date="",
                    listing_date_display=str(item.get("listingDate") or "").strip(),
                    teaser=str(item.get("shortDesc") or "").strip(),
                    work_types=_join_list(item.get("workTypes") or []),
                    url=href or f"{self.base_url}/id/job/{job_id}",
                    raw=item,
                )
            )
        total = int(data.get("total") or len(jobs))
        return jobs, total

    def iter_search(
        self,
        keywords: str = "",
        *,
        max_pages: int = 3,
        max_jobs: int = 0,
        **kwargs: Any,
    ) -> Iterator[SearchPage]:
        """Yield pages newest-first, stopping on exhaustion or caps."""
        seen: set[str] = set()
        yielded = 0
        for page in range(1, max(1, max_pages) + 1):
            result = self.search(keywords, page=page, **kwargs)
            remaining = max_jobs - yielded if max_jobs else None
            if remaining is not None and remaining <= 0:
                break
            fresh = [job for job in result.jobs if job.id not in seen]
            if remaining is not None:
                fresh = fresh[:remaining]
            for job in fresh:
                seen.add(job.id)
            result.jobs = fresh
            yielded += len(fresh)
            yield result

            if len(fresh) == 0:
                break
            if result.total_count and page * result.page_size >= result.total_count:
                break
            if max_jobs and yielded >= max_jobs:
                break

    def get_detail(self, job: Job) -> Job:
        url = job.url or f"{self.base_url}/id/job/{job.id}"
        # One captcha-handoff attempt per detail fetch.
        self._handoff_active = False
        last_error: Exception | None = None
        solved_handoff = False
        for attempt in range(1, self.max_retries + 1):
            self._ensure_browser()
            self._throttle()
            page_obj = self._page
            if page_obj is None:
                raise JobStreetError("browser page not available")
            try:
                resp = page_obj.goto(
                    url,
                    wait_until="domcontentloaded",
                    timeout=int(self.timeout * 1000),
                )
                page_obj.wait_for_timeout(1500)
                self._last_request = time.monotonic()
                status = resp.status if resp else 0
                title = (page_obj.title() or "").lower()
                challenged = status == 403 or "just a moment" in title or "attention required" in title
                if challenged:
                    last_error = BlockedError(f"HTTP {status} challenge for {url}")
                    log.warning("blocked detail (%s/%s): %s", attempt, self.max_retries, last_error)
                    solved_handoff = self._handoff_for_captcha(url)
                    if not solved_handoff:
                        self._warm_up()
                    if attempt == self.max_retries:
                        break
                    time.sleep(min(2 ** attempt + random.random(), 30))
                    continue
                if status >= 400:
                    if status in RETRYABLE_STATUS:
                        last_error = ApiError(f"HTTP {status} for {url}")
                        log.warning(
                            "retryable detail status (%s/%s): %s",
                            attempt,
                            self.max_retries,
                            last_error,
                        )
                        if attempt == self.max_retries:
                            break
                        retry_after = resp.header_value("retry-after") if resp else None
                        if retry_after and retry_after.isdigit():
                            time.sleep(min(int(retry_after), 30))
                        else:
                            time.sleep(min(2 ** attempt + random.random(), 30))
                        continue
                    raise ApiError(f"HTTP {status} for {url}")
                return parse_job_detail(page_obj.content(), job)
            except (BlockedError, ApiError):
                raise
            except Exception as exc:
                last_error = exc
                log.warning("detail request error (%s/%s): %s", attempt, self.max_retries, exc)
                if attempt == self.max_retries:
                    break
                try:
                    self._close_browser()
                    self._ensure_browser()
                except Exception:
                    pass
                time.sleep(min(2 ** attempt + random.random(), 30))
        if solved_handoff and isinstance(last_error, BlockedError):
            # The human solved the challenge on the final attempt; give the
            # recovered session one last navigation before failing.
            log.info("challenge solved after handoff; retrying detail navigation")
            try:
                self._ensure_browser()
                page_obj = self._page
                if page_obj is not None:
                    resp = page_obj.goto(
                        url,
                        wait_until="domcontentloaded",
                        timeout=int(self.timeout * 1000),
                    )
                    page_obj.wait_for_timeout(1500)
                    self._last_request = time.monotonic()
                    status = resp.status if resp else 0
                    title = (page_obj.title() or "").lower()
                    challenged = (
                        status == 403
                        or "just a moment" in title
                        or "attention required" in title
                    )
                    if not challenged and status < 400:
                        return parse_job_detail(page_obj.content(), job)
            except Exception:
                pass
        raise BlockedError(str(last_error)) if isinstance(last_error, BlockedError) else JobStreetError(str(last_error))
