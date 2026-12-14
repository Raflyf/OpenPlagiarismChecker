"""Regression tests for the 2026-12-14 full-audit repair batches.

Pure-function level: no network, no model downloads. The semantic-threshold
test monkeypatches batch_semantic_check and is skipped when torch is absent.
"""
import random

import pytest

# --- is_common_phrase fast path must be exactly equivalent to the old scan ---

def test_common_phrase_equivalence():
    from engine.shingling import COMMON_ACADEMIC_PHRASES, is_common_phrase

    def brute(ngram_text):
        return any(p in ngram_text for p in COMMON_ACADEMIC_PHRASES)

    random.seed(7)
    vocab = "penelitian analisis data hasil yang telah dilakukan oleh berdasarkan dari dalam ini penulis metode digunakan populasi sampel".split()
    cases = list(COMMON_ACADEMIC_PHRASES)
    cases += ["x " + p for p in COMMON_ACADEMIC_PHRASES]
    cases += [p + " y" for p in COMMON_ACADEMIC_PHRASES]
    cases += [" ".join(random.choice(vocab) for _ in range(5)) for _ in range(2000)]
    cases += ["kucing makan ikan segar", "x", ""]
    for c in cases:
        assert is_common_phrase(c) == brute(c), c


# --- H-06: self-exclusion must not match on empty normalized identity ---

def test_self_match_numeric_and_empty_do_not_match():
    from engine.quote_intelligence import is_self_match

    assert is_self_match("student-paper://12345.pdf#deadbeef", "67890.pdf", "abcdef1234567890dead") is False
    assert is_self_match("student-paper://#deadbeef", "", "abcdef1234567890dead") is False


def test_self_match_legitimate_cases_still_match():
    from engine.quote_intelligence import is_self_match

    assert is_self_match("student-paper://skripsi_revisi.pdf#deadbeef", "skripsi.pdf", "abcdef1234567890dead") is True
    assert is_self_match("student-paper://apapun.pdf#abcdef12", "lain.pdf", "abcdef1234567890dead") is True
    assert is_self_match("student-paper://skripsi_lain.pdf#deadbeef", "skripsi.pdf", "abcdef1234567890dead") is False
    assert is_self_match("https://example.com/skripsi.pdf", "skripsi.pdf", "abcdef1234567890dead") is False


# --- H-07: quote classification must not inherit previous sentence's citation ---

def test_uncited_quote_after_cited_sentence_is_uncited():
    from engine.quote_intelligence import split_quotes_by_citation

    res = split_quotes_by_citation(
        'Menurut Smith (2020), penelitian ini penting. "Kutipan tanpa sitasi sama sekali di sini" lalu teks lanjutan.'
    )
    assert res["cited"] == []
    assert res["uncited"] == ["Kutipan tanpa sitasi sama sekali di sini"]


def test_properly_cited_quote_is_cited():
    from engine.quote_intelligence import split_quotes_by_citation

    res = split_quotes_by_citation('"Hasil penelitian meningkat signifikan" (Santoso, 2021).')
    assert res["cited"] == ["Hasil penelitian meningkat signifikan"]


def test_long_quote_over_500_chars_is_detected():
    from engine.quote_intelligence import split_quotes_by_citation

    text = '"' + "sangat panjang " * 60 + '" (Doe, 2022).'
    res = split_quotes_by_citation(text)
    assert len(res["cited"]) + len(res["uncited"]) == 1


# --- H-08: bibliography exclusion only at a real heading line ---

def test_biblio_mention_in_body_does_not_truncate():
    from engine.extractor import clean_text

    doc = (
        "BAB 1 PENDAHULUAN\n" + "kata pengantar " * 20
        + "\nBAB 2 TINJAUAN\n" + "isi penelitian " * 100
        + "\nDAFTAR PUSTAKA disebutkan di kalimat ini sebagai contoh.\n"
        + "kesimpulan penting " * 80
    )
    out = clean_text(doc, exclude_quotes=True, exclude_biblio=True, exclude_abstract=True)
    assert "kesimpulan penting" in out


def test_biblio_heading_line_still_truncates():
    from engine.extractor import clean_text

    doc = (
        "BAB 1 PENDAHULUAN\n" + "isi awal " * 100
        + "\nDAFTAR PUSTAKA\nSmith, J. (2020). Judul buku.\nJones, K. (2021). Buku lain."
    )
    out = clean_text(doc, exclude_quotes=True, exclude_biblio=True, exclude_abstract=True)
    assert "Smith, J." not in out
    assert "isi awal" in out


def test_clean_text_keeps_uncited_removes_cited():
    from engine.extractor import clean_text

    doc = 'Menurut Smith (2020), "penelitian ini sangat penting sekali" dan lanjutan. "Kutipan telanjang tanpa sitasi" di sini.'
    out = clean_text(doc, exclude_quotes=True, exclude_biblio=False, exclude_abstract=False)
    assert "Kutipan telanjang tanpa sitasi" in out
    assert "penelitian ini sangat penting sekali" not in out


# --- char fuzzy: precomputed doc grams give identical results ---

def test_char_fuzzy_precomputed_matches():
    from engine.shingling import compute_char_fuzzy_overlap, get_char_ngrams

    doc = "penelitian ini menunjukkan hasil yang signifikan sekali"
    src = "penelitian ini menunjukkan hasil yang signifikan"
    grams = get_char_ngrams(doc)
    assert compute_char_fuzzy_overlap(doc, src, doc_grams=grams) == compute_char_fuzzy_overlap(doc, src)


# --- M-17: auto semantic threshold clamped at 0.99 ---

def test_semantic_threshold_clamped(monkeypatch):
    pytest.importorskip("torch")
    import engine.semantic_similarity as sem
    from engine.shingling import SimilarityCalculator

    captured = {}

    def fake_batch(unmatched, corpus_by_sentence, threshold=0.88, batch_size=64):
        captured["threshold"] = threshold
        return {}

    monkeypatch.setattr(sem, "batch_semantic_check", fake_batch)
    # Doc hampir identik dengan source (ngram >70.6% -> formula mentah >1.0)
    # ditambah satu kalimat unik agar ada kalimat unmatched untuk dicek.
    base = ("satu dua tiga empat lima enam tujuh delapan sembilan sepuluh " * 30).strip()
    doc = base + ". Kalimat unik ini tidak punya padanan sama sekali di sumber korpus."
    calc = SimilarityCalculator(doc, {"srcA": base})
    calc.set_semantic(True, threshold="auto")
    calc.calculate()
    assert captured.get("threshold") == 0.99


# --- H-17: every phrase source_id is 0 or a valid display index for its URL ---

def test_phrase_source_ids_match_display_order():
    from engine.shingling import SimilarityCalculator

    random.seed(11)
    vocab = "alpha bravo charlie delta echo foxtrot golf hotel india juliet".split()
    doc_words = [random.choice(vocab) for _ in range(600)]
    doc = " ".join(doc_words)
    corpus = {
        "srcA": " ".join(doc_words[:300]),
        "srcB": " ".join(random.choice(vocab) for _ in range(600)),
    }
    sources, _score, phrases = SimilarityCalculator(doc, corpus).set_semantic(False).calculate()
    url_to_id = {s.get("url"): i + 1 for i, s in enumerate(sources)}
    assert phrases, "expected at least one matched phrase"
    for p in phrases:
        if p.get("matched_source"):
            assert p["source_id"] == url_to_id.get(p["matched_source"], 0), p
            assert p.get("matched_text"), "ngram phrase should carry matched_text snippet"
        else:
            assert p["source_id"] == 0


# --- H-18: onesearch URL extraction must not lose/crash on odd payloads ---

def test_onesearch_url_extraction(monkeypatch):
    import engine.web_scraper as ws

    class FakeResp:
        status_code = 200

        def json(self):
            return {"data": [
                {"title": "Judul satu", "description": "abstrak yang cukup panjang untuk lolos dari ambang", "link": "https://contoh.ac.id/satu"},
                {"title": "Judul dua", "description": "abstrak kedua yang juga cukup panjang untuk lolos", "url": "", "link": []},
                {"title": "Judul tiga", "description": "abstrak ketiga yang juga cukup panjang untuk lolos", "url": "https://contoh.ac.id/tiga", "link": "https://abaikan.example/"},
            ]}

    class FakeSession:
        def get(self, *a, **k):
            return FakeResp()

    monkeypatch.setattr(ws, "_get_session", lambda: FakeSession())
    urls, texts = ws.fetch_onesearch_id("probe pengetahuan umum indonesia")
    assert urls == ["https://contoh.ac.id/satu", "https://contoh.ac.id/tiga"]
    assert len(texts) == 2


# --- H-01: advanced_fetch follows only safe redirects ---

class _FakeResp:
    def __init__(self, status, headers=None, body=b""):
        self.status_code = status
        self.headers = headers or {}
        self.encoding = "utf-8"
        self._body = body

    def iter_content(self, chunk_size=8192):
        yield self._body


class _FakeSession:
    def __init__(self, mapping):
        self.mapping = mapping
        self.calls = []

    def get(self, url, **kw):
        self.calls.append(url)
        return self.mapping[url]


def test_fetch_direct_blocks_redirect_to_private_ip():
    from engine import advanced_fetch as af

    s = _FakeSession({"https://example.com/a": _FakeResp(302, {"Location": "http://127.0.0.1:8500/admin"})})
    assert af.fetch_direct("https://example.com/a", session=s) == ""
    assert s.calls == ["https://example.com/a"]


def test_fetch_direct_follows_safe_relative_redirect():
    from engine import advanced_fetch as af

    body = b"<article>" + b"konten tujuan akhir halaman. " * 30 + b"</article>"
    s = _FakeSession({
        "https://example.com/c": _FakeResp(301, {"Location": "/d"}),
        "https://example.com/d": _FakeResp(200, {}, body),
    })
    out = af.fetch_direct("https://example.com/c", session=s)
    assert s.calls == ["https://example.com/c", "https://example.com/d"]
    assert len(out) > 200


# --- H-13: circuit breaker trips only after consecutive failures ---

def test_circuit_breaker_threshold():
    from engine.web_scraper import APICircuitBreaker, call_api_safe_v2

    APICircuitBreaker._FAILED_APIS.clear()
    APICircuitBreaker._FAIL_COUNTS.clear()

    def empty(probe, cutoff_year=None):
        return ([], [])

    def ok(probe, cutoff_year=None):
        return (["https://x"], [])

    # Sparse-but-healthy APIs legitimately return empty often: a few empties
    # must not trip the breaker (reaudit R2 — threshold is 12 consecutive).
    for _ in range(3):
        call_api_safe_v2("t1", empty, "p")
    assert APICircuitBreaker.is_available("t1")
    for _ in range(9):
        call_api_safe_v2("t1", empty, "p")
    assert not APICircuitBreaker.is_available("t1")
    APICircuitBreaker.record_success("t1")
    assert APICircuitBreaker.is_available("t1")
    call_api_safe_v2("t1", ok, "p")
    assert APICircuitBreaker.is_available("t1")


# --- M-13: single-pass extraction keeps hidden text out of visible, in raw ---

def test_extractor_hidden_font_split(tmp_path):
    fitz = pytest.importorskip("fitz")
    from engine.extractor import extract_text_auto

    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), "Teks terlihat utama dokumen penelitian ini.", fontsize=11)
    page.insert_text((72, 120), "KataAjaibTersembunyi harus hanya di raw.", fontsize=2.5)
    pdf_path = str(tmp_path / "uji.pdf")
    doc.save(pdf_path)
    doc.close()

    clean, _warns, raw, hidden_spans = extract_text_auto(
        pdf_path, exclude_quotes=True, exclude_biblio=True, return_hidden=True
    )
    assert "Teks terlihat utama" in clean
    assert "KataAjaibTersembunyi" not in clean
    assert "KataAjaibTersembunyi" in raw
    assert hidden_spans, "small-font span should be reported as hidden"


# --- Reaudit R1: bibliography exclusion must work on flattened PDF text ---

def test_biblio_flat_pdf_text_cut_but_mention_kept():
    from engine.extractor import clean_text

    # Flattened like PDF pipeline output (space-joined spans, no newlines):
    # real heading followed by entries with years must be cut.
    flat = (
        "BAB 1 PENDAHULUAN " + "isi penelitian " * 120
        + "DAFTAR PUSTAKA Adi Pratama, S. (2020). Judul buku pertama. Jones, K. (2021). Buku kedua."
    )
    out = clean_text(flat, exclude_quotes=False, exclude_biblio=True, exclude_abstract=False)
    assert "Adi Pratama" not in out
    assert "isi penelitian" in out

    # In-body mention followed by lowercase verb must NOT cut.
    mention = (
        "BAB 1 PENDAHULUAN " + "isi penelitian " * 120
        + "DAFTAR PUSTAKA disebutkan di bagian akhir dokumen ini sebagai lampiran. "
        + "kesimpulan penting " * 40
    )
    out2 = clean_text(mention, exclude_quotes=False, exclude_biblio=True, exclude_abstract=False)
    assert "kesimpulan penting" in out2


# --- Reaudit R3: citations containing periods are still citations ---

def test_citation_with_abbreviation_periods():
    from engine.quote_intelligence import split_quotes_by_citation

    res = split_quotes_by_citation('"Hasil meningkat signifikan" (Smith et al. 2024).')
    assert res["cited"] == ["Hasil meningkat signifikan"]
    res2 = split_quotes_by_citation('Menurut Dr. Smith (2024), "hasilnya sangat meyakinkan" dan terbukti.')
    assert res2["cited"] == ["hasilnya sangat meyakinkan"]


# --- Reaudit R4: identical cited/uncited twins — only the cited copy is removed ---

def test_clean_text_twin_quotes_positional():
    from engine.extractor import clean_text

    doc = '"Teks yang sama persis" kata pembuka. Menurut Lee (2019), "Teks yang sama persis" hal ini.'
    out = clean_text(doc, exclude_quotes=True, exclude_biblio=False, exclude_abstract=False)
    assert out.count("Teks yang sama persis") == 1


# --- Reaudit R10: punctuation-only tokens (dashes) must not break matching ---

def test_dash_tokens_do_not_break_ngram_matching():
    from engine.shingling import SimilarityCalculator

    words = ("penelitian analisis data hasil menunjukkan bahwa metode pengujian hipotesis "
             "dalam konteks sosial masyarakat indonesia modern — berbasis bukti empiris lapangan — ").split()
    doc = " ".join(words * 20)
    _sources, score, _phrases = SimilarityCalculator(doc, {"srcA": doc}).set_semantic(False).calculate()
    assert score > 99.0


# --- Reaudit N9: partial Supabase pagination failure must not look complete ---

def test_bank_urls_pagination_failure_returns_none(monkeypatch):
    import engine.supabase_client as sc

    monkeypatch.setattr(sc, "is_supabase_configured", lambda: True)

    class FakeResp:
        def __init__(self, rows):
            self.status_code = 200
            self._rows = rows

        def json(self):
            return self._rows

    def fake_retry(method, url, **kw):
        if "offset=1000" in url:
            return None  # chunk gagal (setelah retry internal)
        return FakeResp([{"url": f"https://x/{i}"} for i in range(1000)])

    monkeypatch.setattr(sc, "_request_with_retry", fake_retry)
    assert sc.get_bank_urls_supabase() is None


def test_bank_urls_pagination_success(monkeypatch):
    import engine.supabase_client as sc

    monkeypatch.setattr(sc, "is_supabase_configured", lambda: True)

    class FakeResp:
        def __init__(self, rows):
            self.status_code = 200
            self._rows = rows

        def json(self):
            return self._rows

    def fake_retry(method, url, **kw):
        import re as _re

        off = int(_re.search(r"offset=(\d+)", url).group(1))
        if off == 0:
            return FakeResp([{"url": f"https://x/{i}"} for i in range(1000)])
        if off == 1000:
            return FakeResp([{"url": f"https://x/{i}"} for i in range(1000, 1005)])
        return FakeResp([])

    monkeypatch.setattr(sc, "_request_with_retry", fake_retry)
    urls = sc.get_bank_urls_supabase()
    assert urls is not None and len(urls) == 1005


# --- Parity: small-match filter (Turnitin-style, opt-in) ---

def test_small_match_filter_excludes_short_runs():
    from engine.shingling import SimilarityCalculator

    doc_words = [f"kata{i}" for i in range(100)]
    filler = "pengisi lain sepenuhnya berbeda sama sekali sekarang juga penuh".split()
    source = " ".join(doc_words[:30] + filler + doc_words[50:55] + filler + doc_words[95:])
    doc = " ".join(doc_words)

    plain = SimilarityCalculator(doc, {"s": source}).set_semantic(False).calculate()
    filtered = (
        SimilarityCalculator(doc, {"s": source})
        .set_semantic(False)
        .set_small_match_words(8)
        .calculate()
    )
    assert filtered[1] < plain[1] - 2.0  # 5-word run removed (5 of 100 words = 5 points)
    assert all(len(p["text"].split()) >= 8 for p in filtered[2])


# --- Reaudit: SSRF guard literal cases (incl. CGNAT now blocked) ---

def test_is_safe_url_literals():
    from engine.web_scraper import is_safe_url

    assert is_safe_url("http://127.0.0.1/admin") is False
    assert is_safe_url("http://169.254.169.254/latest/meta-data") is False
    assert is_safe_url("http://[::ffff:127.0.0.1]/") is False
    assert is_safe_url("http://localhost:5001/") is False
    assert is_safe_url("http://10.0.0.5/") is False
    assert is_safe_url("http://192.168.1.1/") is False
    assert is_safe_url("http://100.64.1.1/") is False  # CGNAT range, uaudit R-security F3
    assert is_safe_url("ftp://example.com/x") is False


# --- Reaudit: scrapling tier is inert by default and fail-closed ---

def test_scrapling_fetch_disabled_by_default(monkeypatch):
    monkeypatch.delenv("SCRAPLING_ENABLED", raising=False)
    from engine import scrapling_fetch as sf

    assert sf.fetch_best("https://example.com/artikel") == ""


def test_scrapling_page_without_final_url_fail_closed(monkeypatch):
    from engine import scrapling_fetch as sf

    class FakeEl:
        def get(self):
            return "<body>teks</body>"

    class FakePage:
        status = 200
        url = None

        def css(self, sel):
            return FakeEl()

    monkeypatch.setattr(sf, "_is_safe", lambda u: True)
    assert sf._page_to_text(FakePage()) == ""


# --- Reaudit: PDF page cap + warning ---

def test_pdf_page_cap(monkeypatch, tmp_path):
    fitz = pytest.importorskip("fitz")
    import engine.extractor as extractor

    monkeypatch.setattr(extractor, "_MAX_PDF_PAGES", 3)
    doc = fitz.open()
    for i in range(5):
        page = doc.new_page()
        page.insert_text((72, 72), f"HalamanNomor{i} konten penelitian unik.", fontsize=11)
    pdf_path = str(tmp_path / "cap.pdf")
    doc.save(pdf_path)
    doc.close()

    clean, warns, raw, _hidden = extractor.extract_text_auto(
        pdf_path, exclude_quotes=True, exclude_biblio=True, return_hidden=True
    )
    assert "HalamanNomor0" in clean
    assert "HalamanNomor4" not in clean
    assert any("dibatasi" in w for w in warns)
