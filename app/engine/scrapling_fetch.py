"""Tier opsional Scrapling untuk halaman anti-bot/JS (audit 2026-12-14, Batch G).

Aktif HANYA bila:
  - paket `scrapling` terinstall (core; tier browser StealthyFetcher butuh
    extra fetchers + browser hasil `scrapling install`), DAN
  - env SCRAPLING_ENABLED=1 (tier Fetcher), SCRAPLING_STEALTHY=1 (tier browser).

Default MATI: tanpa flag ini jalur scrape lama berperilaku identik.
Tier:
  1. Fetcher (curl_cffi, impersonation TLS/JA3) — HTTP sinkron cepat.
     curl_cffi menolak redirect ke IP internal secara bawaan (terverifikasi
     probe lokal: ConnectionError SSRF protection); URL final tetap
     divalidasi ulang di sini.
  2. StealthyFetcher (browser patchright) — hanya bila SCRAPPING_STEALTHY=1,
     dibatasi semaphore 2 agar tidak meledakkan threadpool scrape.

URL input WAJIB sudah lolos is_safe_url di pemanggil (scrape_url); modul ini
memvalidasi ulang input dan URL final sebagai defense-in-depth.
"""

import importlib.util
import logging
import os
import threading

logger = logging.getLogger(__name__)

_STEALTHY_SEMAPHORE = threading.Semaphore(2)
_TIMEOUT = int(os.environ.get("SCRAPLING_TIMEOUT", "15"))


_AVAILABLE = None


def available() -> bool:
    # Cache hasil find_spec: dipanggil per scrape_url pada jalur fallback dan
    # memicu import-lock contention pada banyak thread (reaudit perf N-B).
    global _AVAILABLE
    if _AVAILABLE is None:
        _AVAILABLE = importlib.util.find_spec("scrapling") is not None
    return _AVAILABLE


def enabled() -> bool:
    return available() and os.environ.get("SCRAPLING_ENABLED", "0") == "1"


def _is_safe(url) -> bool:
    try:
        from .web_scraper import is_safe_url
    except ImportError:
        from web_scraper import is_safe_url
    return is_safe_url(url)


def _clean_html_to_text(html: str) -> str:
    try:
        from .advanced_fetch import _clean_html_to_text as clean
    except ImportError:
        from advanced_fetch import _clean_html_to_text as clean
    return clean(html)


def _page_to_text(page) -> str:
    """Ekstraksi teks dari scrapling Response (selector API)."""
    status = getattr(page, "status", None)
    if status != 200:
        return ""
    final_url = getattr(page, "url", None)
    # Fail-closed: respons tanpa URL final tidak dapat divalidasi.
    if not final_url or not _is_safe(final_url):
        logger.warning("[Scrapling] URL final tidak aman, ditolak: %s", str(final_url)[:80])
        return ""
    html = None
    for selector in ("article", "main", "body"):
        try:
            got = page.css(selector).get()
        except Exception:
            got = None
        if got:
            html = got
            break
    if not html:
        return ""
    return _clean_html_to_text(html)


def _fetch_fetcher(url: str) -> str:
    from scrapling.fetchers import Fetcher

    try:
        page = Fetcher.get(url, stealthy_headers=True, impersonate="chrome", timeout=_TIMEOUT)
    except TypeError:
        page = Fetcher.get(url, stealthy_headers=True, timeout=_TIMEOUT)
    return _page_to_text(page)


def _fetch_stealthy(url: str) -> str:
    if os.environ.get("SCRAPLING_STEALTHY", "0") != "1":
        return ""
    if not _STEALTHY_SEMAPHORE.acquire(blocking=False):
        logger.debug("[Scrapling] Stealthy semaphore penuh (2), lewati tier browser untuk %s", url[:60])
        return ""
    try:
        from scrapling.fetchers import StealthyFetcher

        try:
            # Timeout StealthyFetcher dalam MILIDETIK (semantik Playwright),
            # berbeda dengan Fetcher yang memakai detik — terbukti empiris:
            # nilai 30 membuat goto timeout 30ms dan tier selalu kosong.
            page = StealthyFetcher.fetch(
                url, headless=True, disable_resources=True, block_ads=True, timeout=_TIMEOUT * 1000
            )
        except TypeError:
            page = StealthyFetcher.fetch(url, headless=True)
        return _page_to_text(page)
    except Exception as e:
        logger.debug("[Scrapling] StealthyFetcher gagal untuk %s: %s", url[:60], e)
        return ""
    finally:
        _STEALTHY_SEMAPHORE.release()


def fetch_best(url: str) -> str:
    """Coba tier Scrapling berurutan; kembalikan teks terpanjang yang didapat.

    Mengembalikan "" bila tidak aktif/tidak tersedia/gagal — pemanggil
    memperlakukannya sebagai tidak ada tambahan, bukan error.
    """
    if not enabled() or not url or not _is_safe(url):
        return ""
    best = ""
    try:
        text = _fetch_fetcher(url)
        if len(text) > len(best):
            best = text
    except Exception as e:
        logger.debug("[Scrapling] Fetcher gagal untuk %s: %s", url[:60], e)
    if len(best) < 1500:
        try:
            text = _fetch_stealthy(url)
            if len(text) > len(best):
                best = text
        except Exception as e:
            logger.debug("[Scrapling] Tier stealthy gagal untuk %s: %s", url[:60], e)
    return best
