import fitz

# Suppress MuPDF verbose errors (CID fonts, patterns, etc.)
fitz.TOOLS.mupdf_display_errors(False)
import re
import logging
from typing import List

logger = logging.getLogger(__name__)

# Pre-compiled Regex Patterns (Phase 3 #7)
RE_ZERO_WIDTH = re.compile(r'[\u200B-\u200D\uFEFF]')
RE_CYRILLIC_HOMOGLYPHS = re.compile(r'[асеорхуАСЕОРХУ]')
RE_SPACES = re.compile(r'\s+')
RE_HEADING_BAB1_LONG = re.compile(r'(?:BAB|CHAPTER)\s+(?:I|1)[\s:.\n]*(?:PENDAHULUAN|INTRODUCTION)\b')
RE_HEADING_BAB1_SHORT = re.compile(r'BAB\s+(?:I|1)\b')
RE_TOC_ENTRY_END = re.compile(r'[\s\.]*\d{1,3}\s*$')
RE_STRAIGHT_QUOTES = re.compile(r'"[^"]{1,2000}"')
RE_SMART_QUOTES = re.compile(r'“[^”]{1,2000}”')
RE_NEWLINES = re.compile(r'\n+')
RE_SENTENCE_SPLIT = re.compile(r'(?<=[.!?;])\s+')

def detect_manipulation(text: str, hidden_word_count: int = 0) -> List[str]:
    """Mendeteksi trik manipulasi dokumen untuk mencurangi mesin deteksi plagiarisme"""
    warnings = []
    # 1. Deteksi Zero-Width Characters (diselipkan antar huruf agar kata tidak terbaca)
    zero_width_chars = RE_ZERO_WIDTH.findall(text)
    if len(zero_width_chars) > 20:
        warnings.append("MANIPULASI TERDETEKSI: Ditemukan karakter tak terlihat (Zero-Width Space) yang digunakan untuk mengelabui sistem.")
    
    # 2. Deteksi huruf Cyrillic Homoglyphs (Huruf Rusia yang terlihat seperti huruf A, E, O latin)
    # Ini sangat umum digunakan untuk memutus N-Gram
    cyrillic_chars = RE_CYRILLIC_HOMOGLYPHS.findall(text)
    if len(cyrillic_chars) > 30:
        warnings.append("MANIPULASI TERDETEKSI: Ditemukan penggunaan huruf Cyrillic (Rusia) ilegal yang menyamar sebagai abjad Latin.")

    # 3. Deteksi teks tersembunyi (font mungil / warna putih) yang disuntik untuk
    # menggelembungkan jumlah kata sehingga persentase similarity turun. Kata semacam
    # ini sudah dibuang saat ekstraksi; di sini hanya memberi peringatan bila signifikan.
    if hidden_word_count > 30:
        warnings.append(f"MANIPULASI TERDETEKSI: Ditemukan ~{hidden_word_count} kata teks tersembunyi (font mungil/tak terlihat) yang disuntikkan untuk menurunkan persentase similarity.")

    return warnings

# Ambang teks tersembunyi: font < 4pt dianggap tak terbaca mata manusia
MIN_VISIBLE_FONT_SIZE = 4.0

import os as _os_for_caps

try:
    _MAX_PDF_PAGES = int(_os_for_caps.environ.get("PDF_MAX_PAGES", "1000"))
except (TypeError, ValueError):
    _MAX_PDF_PAGES = 1000

def _extract_visible_text(doc):
    """Ekstrak teks, BUANG span dengan font mungil (< 4pt) yang tak terbaca mata.
    Mengembalikan (visible_text, hidden_word_count, any_dropped, hidden_spans).
    hidden_spans: list (page_index, (x0,y0,x1,y1)) untuk highlight di report PDF.

    PENTING: warna putih SENGAJA tidak dipakai sebagai sinyal, karena teks putih
    dipakai secara sah untuk label di atas kotak diagram (mis. "Raw Email",
    "Tokenizing") -> membuangnya = false positive + mengubah denominator dokumen bersih.
    Font mungil (< 4pt) adalah sinyal anti-cheat yang andal dan tak muncul di dokumen normal.

    Mengembalikan (visible_text, raw_text, hidden_word_count, any_dropped, hidden_spans)
    dari SATU lintasan span: visible membuang font <4pt, raw memuat semua span
    (untuk skor kedua "fooled")."""
    visible_parts = []
    raw_page_texts = []
    hidden_word_count = 0
    any_dropped = False
    hidden_spans = []
    for page_index, page in enumerate(doc):
        if page_index >= _MAX_PDF_PAGES:
            break
        pd = page.get_text("dict")
        raw_parts = []
        for block in pd.get("blocks", []):
            for line in block.get("lines", []):
                for span in line.get("spans", []):
                    span_text = span.get("text", "")
                    # Raw memuat SEMUA span (termasuk hidden) — konstruksi
                    # per-span + spasi dipertahankan persis dari loop lama
                    # agar output bit-identik dengan jalur dua-lintasan.
                    if span_text:
                        raw_parts.append(span_text)
                        raw_parts.append(" ")
                    if not span_text.strip():
                        continue
                    if span.get("size", 12.0) < MIN_VISIBLE_FONT_SIZE:
                        hidden_word_count += len(span_text.split())
                        any_dropped = True
                        bbox = span.get("bbox")
                        if bbox:
                            hidden_spans.append((page_index, tuple(bbox)))
                        continue
                    visible_parts.append(span_text)
                visible_parts.append(" ")
            visible_parts.append(" ")
            raw_parts.append(" ")
        raw_page_texts.append("".join(raw_parts) + " ")
    return "".join(visible_parts), "".join(raw_page_texts), hidden_word_count, any_dropped, hidden_spans

def extract_text_from_pdf(filepath: str, exclude_quotes: bool = True, exclude_biblio: bool = True, return_hidden: bool = False, fast_mode: bool = False, exclude_abstract: bool = True):
    """Extract text from PDF with robust error handling"""
    text = ""
    hidden_word_count = 0
    doc = None
    # [FITUR OCR 26 Sep] warnings diinisialisasi di awal agar blok OCR di dalam
    # try bisa menambahkan peringatan tanpa NameError.
    manipulation_warnings = []
    try:
        doc = fitz.open(filepath)
        if len(doc) > _MAX_PDF_PAGES:
            manipulation_warnings.append(
                f"Dokumen melebihi {_MAX_PDF_PAGES} halaman; ekstraksi dibatasi pada {_MAX_PDF_PAGES} halaman pertama."
            )
        # Deteksi teks font-mungil (anti-cheat): visible & raw dibangun dari
        # satu lintasan span yang sama oleh _extract_visible_text. Loop raw
        # terpisah di bawah hanya dipakai sebagai fallback (fast_mode/error).
        raw_text = None
        try:
            if fast_mode:
                vis_text, hidden_word_count, any_dropped, hidden_spans = "", 0, False, []
            else:
                vis_text, raw_text, hidden_word_count, any_dropped, hidden_spans = _extract_visible_text(doc)
        except Exception as vis_e:
            logger.warning("Failed to extract visible text, falling back to raw text: %s", vis_e)
            vis_text, hidden_word_count, any_dropped, hidden_spans = "", 0, False, []
            raw_text = None
        # Teks mentah (SEMUA span, termasuk hidden) untuk skor "fooled".
        # [PERBAIKAN 26 Sep — temuan validasi Laila] Versi lama memakai
        # `page.get_text()` polos yang TIDAK menangkap seluruh teks tersembunyi:
        # pada dokumen uji, get_text() hanya mengembalikan 9.316 kata sementara
        # span-based mengembalikan 19.981 kata (5.679 di antaranya hidden 2.5pt).
        # Akibatnya skor "fooled" salah — denominatornya tidak menggelembung penuh
        # sehingga tidak mencerminkan skor mesin yang tertipu (target Turnitin).
        # Sekarang raw_text dibangun dari SEMUA span agar akurat.
        if raw_text is None:
            # Fallback (fast_mode/gagal): teks mentah dari SEMUA span, per-span
            # dipisah SPASI (bukan newline) agar kata hidden tidak menempel
            # menjadi satu token raksasa (temuan validasi Laila).
            raw_text = ""
            for _pn, page in enumerate(doc):
                if _pn >= _MAX_PDF_PAGES:
                    break
                page_dict = page.get_text("dict")
                page_parts = []
                for block in page_dict.get("blocks", []):
                    for line in block.get("lines", []):
                        for span in line.get("spans", []):
                            st = span.get("text", "")
                            if st:
                                page_parts.append(st)
                                page_parts.append(" ")
                    page_parts.append(" ")
                raw_text += "".join(page_parts) + " "

        if any_dropped and vis_text.strip():
            text = vis_text
        else:
            text = raw_text

        # [FITUR OCR 26 Sep] PDF scan: teks digital hampir nol. Jalankan OCR bila
        # engine tersedia; bila tidak, beri peringatan EKSPLISIT agar pengguna tidak
        # menerima skor 0% yang menyesatkan (false negative paling berbahaya).
        ocr_used = False
        if len(text.strip()) < 100 and doc is not None:
            try:
                from .ocr_support import looks_like_scanned_pdf, ocr_pdf, ocr_status_message
            except ImportError:
                try:
                    from ocr_support import looks_like_scanned_pdf, ocr_pdf, ocr_status_message
                except ImportError:
                    looks_like_scanned_pdf = None

            if looks_like_scanned_pdf is not None and looks_like_scanned_pdf(doc):
                logger.info("PDF terdeteksi scan — mencoba OCR...")
                ocr_text = ocr_pdf(filepath)
                if ocr_text and len(ocr_text.strip()) > 100:
                    text = ocr_text
                    raw_text = ocr_text
                    ocr_used = True
                    logger.info("OCR berhasil: %d karakter.", len(text))
                else:
                    # OCR tidak tersedia / gagal -> jangan diam. Simpan pesan agar
                    # caller bisa menampilkan peringatan ke pengguna.
                    manipulation_warnings.append(ocr_status_message())

        if not text.strip():
            # Sertakan peringatan yang sudah terkumpul (mis. status OCR) —
            # sebelumnya terbuang dan pengguna hanya melihat pesan generik.
            _detail = " ".join(m for m in manipulation_warnings if m)
            _msg = (
                "PDF tidak mengandung teks yang bisa dibaca. "
                "Dokumen kemungkinan hasil scan dan OCR tidak tersedia/gagal. "
                "Pasang Tesseract OCR untuk mendukung PDF scan."
            )
            if _detail:
                _msg += f" Detail: {_detail}"
            raise Exception(_msg)

    except Exception as e:
        raise Exception(f"Failed to extract PDF: {str(e)}")
    finally:
        if doc is not None:
            doc.close()

    # [FITUR OCR 26 Sep] extend (bukan assign) agar peringatan OCR yang sudah
    # ditambahkan di blok try tidak tertimpa.
    manipulation_warnings.extend(detect_manipulation(text, hidden_word_count))

    cleaned_text = clean_text(text, exclude_quotes, exclude_biblio, exclude_abstract)

    # Bersihkan Zero-width chars dari teks agar tetap bisa di-cek similarity-nya
    cleaned_text = RE_ZERO_WIDTH.sub('', cleaned_text)
    # Normalkan huruf Cyrillic kembali ke Latin agar usahanya sia-sia
    cyrillic_to_latin = str.maketrans('асеорхуАСЕОРХУ', 'aceopxyACEOPXY')
    cleaned_text = cleaned_text.translate(cyrillic_to_latin)

    if return_hidden:
        # Bersihkan raw_text dengan cara yang sama
        raw_cleaned = clean_text(raw_text, exclude_quotes, exclude_biblio, exclude_abstract)
        raw_cleaned = RE_ZERO_WIDTH.sub('', raw_cleaned)
        raw_cleaned = raw_cleaned.translate(cyrillic_to_latin)
        return cleaned_text, manipulation_warnings, raw_cleaned, hidden_spans

    return cleaned_text, manipulation_warnings

def _extract_visible_docx(doc):
    """
    Ekstrak teks dari DOCX, BUANG bagian (run) yang memiliki font mungil (< 4pt),
    berwarna putih, atau diatur tersembunyi (hidden).

    Catatan asimetri yang SENGAJA dipertahankan (audit CQ-10): jalur PDF
    mempertahankan teks putih (label sah di atas diagram/gambar), sedangkan
    DOCX membuang run putih karena pada DOCX run putih nyaris selalu padding
    manipulasi. Konsekuensinya skor manipulasi yang sama tidak persis
    sebanding lintas format — didokumentasikan, bukan disamakan diam-diam.
    """
    visible_parts = []
    raw_parts = []
    hidden_word_count = 0
    any_dropped = False
    
    def process_runs(runs):
        nonlocal hidden_word_count, any_dropped
        for run in runs:
            text = run.text
            if not text.strip():
                raw_parts.append(text)
                visible_parts.append(text)
                continue
                
            is_hidden = False
            # 1. Cek properti font 'hidden'
            if run.font.hidden:
                is_hidden = True
            # 2. Cek font size sangat kecil (< 4pt)
            elif getattr(run.font.size, 'pt', None) is not None and getattr(run.font.size, 'pt', None) < 4:
                is_hidden = True
            # 3. Cek warna putih
            elif run.font.color and run.font.color.rgb and str(run.font.color.rgb) == "FFFFFF":
                is_hidden = True
                
            raw_parts.append(text)
            
            if is_hidden:
                hidden_word_count += len(text.split())
                any_dropped = True
            else:
                visible_parts.append(text)
                
    for p in doc.paragraphs:
        process_runs(p.runs)
        raw_parts.append("\n")
        visible_parts.append("\n")
        
    for table in doc.tables:
        for row in table.rows:
            for cell in row.cells:
                for p in cell.paragraphs:
                    process_runs(p.runs)
                    raw_parts.append("\n")
                    visible_parts.append("\n")
                    
    return "".join(visible_parts), hidden_word_count, any_dropped, "".join(raw_parts)


def extract_text_from_docx(docx_path: str, exclude_quotes: bool = True, exclude_biblio: bool = True, return_hidden: bool = False, fast_mode: bool = False, exclude_abstract: bool = True):
    """Extract text from .docx (Word). Mendeteksi trik manipulasi font."""
    from docx import Document
    import zipfile as _zipfile

    # Cap ukuran terkompresi (anti zip-bomb): DOCX adalah ZIP; file .doc
    # lama bukan ZIP sehingga pemeriksaan ini dilewati dan kesalahan parse
    # asli dari python-docx yang muncul.
    try:
        with _zipfile.ZipFile(docx_path) as _zf:
            _uncompressed = sum(i.file_size for i in _zf.infolist())
    except Exception:
        _uncompressed = 0
    if _uncompressed > 200_000_000:
        raise Exception("Ukuran dokumen terkompresi terlalu besar (potensi zip bomb).")
    doc = Document(docx_path)
    
    vis_text, hidden_word_count, any_dropped, raw_text = _extract_visible_docx(doc)
    
    if not raw_text.strip():
        raise Exception("DOCX appears to be empty")
        
    # Gunakan text asli (raw) jika fast_mode atau tidak ada manipulasi agar skor jujur 100% konsisten
    if any_dropped and vis_text.strip() and not fast_mode:
        text = vis_text
    else:
        text = raw_text

    manipulation_warnings = detect_manipulation(text, hidden_word_count)
    cleaned_text = clean_text(text, exclude_quotes, exclude_biblio, exclude_abstract)
    cleaned_text = RE_ZERO_WIDTH.sub('', cleaned_text)
    cyrillic_to_latin = str.maketrans('асеорхуАСЕОРХУ', 'aceopxyACEOPXY')
    cleaned_text = cleaned_text.translate(cyrillic_to_latin)
    
    if return_hidden:
        raw_cleaned = clean_text(raw_text, exclude_quotes, exclude_biblio, exclude_abstract)
        raw_cleaned = RE_ZERO_WIDTH.sub('', raw_cleaned)
        raw_cleaned = raw_cleaned.translate(cyrillic_to_latin)
        return cleaned_text, manipulation_warnings, raw_cleaned, []
    return cleaned_text, manipulation_warnings


def extract_text_auto(filepath, exclude_quotes=True, exclude_biblio=True, return_hidden=False, fast_mode=False, exclude_abstract=True):
    """Deteksi ekstensi lalu ekstrak (.pdf/.docx/.txt). Satu pintu untuk semua format."""
    low = filepath.lower()
    if low.endswith(".docx") or low.endswith(".doc"):
        return extract_text_from_docx(filepath, exclude_quotes, exclude_biblio, return_hidden=return_hidden, exclude_abstract=exclude_abstract)
    if low.endswith(".txt"):
        res = extract_text_from_txt(filepath)
        if return_hidden: return res, [], res, []
        return res, []
    return extract_text_from_pdf(filepath, exclude_quotes, exclude_biblio, return_hidden=return_hidden, fast_mode=fast_mode, exclude_abstract=exclude_abstract)


def extract_text_from_txt(txt_path):
    """Extract text from TXT with automatic encoding detection"""
    try:
        import chardet
        
        # Detect encoding
        with open(txt_path, 'rb') as f:
            raw_data = f.read()
        
        if not raw_data:
            raise Exception("File is empty")
        
        detected = chardet.detect(raw_data)
        encoding = detected['encoding'] or 'utf-8'
        
        # Try detected encoding with fallbacks
        encodings_to_try = [encoding, 'utf-8', 'latin-1', 'cp1252', 'iso-8859-1']
        
        for enc in encodings_to_try:
            try:
                return raw_data.decode(enc)
            except (UnicodeDecodeError, AttributeError):
                continue
        
        # Last resort: decode with errors='replace'
        return raw_data.decode('utf-8', errors='replace')
        
    except Exception as e:
        raise Exception(f"Failed to extract TXT: {str(e)}")

RE_BIBLIO_HEADING = re.compile(
    r"(?im)^[ \t]*(?:\d{1,2}\.\s*)?(?:DAFTAR PUSTAKA|DAFTAR REFERENSI|REFERENCES|BIBLIOGRAPHY)\s*:?[ \t]*$"
)


def _bibliography_cut(text):
    """Indeks heading bibliografi baris-utuh terakhir (>50% dokumen), atau -1.

    Dihitung pada teks RAW (sebelum whitespace di-collapse) agar penyebutan
    frasa bibliografi di tengah kalimat body tidak memotong ekor dokumen —
    perilaku lama memakai rfind bebas yang melakukan itu.
    """
    last = None
    for m in RE_BIBLIO_HEADING.finditer(text):
        last = m
    if last is not None and last.start() > len(text) * 0.5:
        return last.start()
    return -1


_RE_BIBLIO_FLAT = re.compile(
    r"(?<![A-Za-z])(?:DAFTAR PUSTAKA|Daftar Pustaka|DAFTAR REFERENSI|Daftar Referensi|REFERENCES|References|BIBLIOGRAPHY|Bibliography)(?=\s*:?\s+[A-Z0-9])"
)


def _bibliography_cut_flat(flat_text):
    """Heading bibliografi pada teks yang sudah di-collapse (jalur PDF).

    Teks hasil ekstraksi PDF tidak memiliki newline (span digabung spasi),
    sehingga regex baris-utuh tidak pernah cocok: eksklusi bibliografi PDF
    adalah no-op sebelum perbaikan ini (terbukti pada dokumen uji nyata).
    Heading pada teks datar hanya diterima bila frasa diikuti token
    berkapital dan jendela 160 karakter berikutnya memuat tahun sitasi;
    penyebutan di kalimat body ("DAFTAR PUSTAKA disebutkan ...") gagal di
    kedua syarat itu sehingga tidak memotong ekor dokumen.
    """
    cut = -1
    for m in _RE_BIBLIO_FLAT.finditer(flat_text):
        if m.start() <= len(flat_text) * 0.5:
            continue
        window = flat_text[m.end():m.end() + 160]
        if re.search(r"\b(?:19|20)\d{2}\b", window):
            cut = m.start()
    return cut


def clean_text(text, exclude_quotes=True, exclude_biblio=True, exclude_abstract=True):
    if exclude_biblio:
        _cut = _bibliography_cut(text)
        if _cut != -1:
            text = text[:_cut]
    text = RE_SPACES.sub(' ', text).strip()
    if exclude_biblio:
        # Lapis kedua untuk teks datar hasil PDF (lihat _bibliography_cut_flat).
        _cut_flat = _bibliography_cut_flat(text)
        if _cut_flat != -1:
            text = text[:_cut_flat].rstrip()

    # [1] Exclude Front Matter (Cover, Pengesahan, Daftar Isi) - Standar Industri
    upper_text = text.upper()

    # Pola heading bab asli: "BAB I" / "BAB 1" diikuti KONTEN nyata (PENDAHULUAN).
    # Regex ini lebih presisi karena mencegah Lembar Konsultasi / Abstrak yang sekadar menyebut "BAB I".
    chosen_idx = -1
    for m in RE_HEADING_BAB1_LONG.finditer(upper_text):
        idx = m.start()
        # Ambil 40 karakter setelah match untuk cek apakah ini entri daftar isi
        tail = text[m.end():m.end() + 40]
        # Entri daftar isi: didominasi titik-titik atau langsung angka halaman
        dot_ratio = tail.count('.') / max(len(tail), 1)
        is_toc_entry = dot_ratio > 0.3 or bool(RE_TOC_ENTRY_END.match(tail[:15]))
        if not is_toc_entry:
            chosen_idx = idx
            break

    # Fallback: jika regex spesifik gagal (sangat jarang), gunakan regex lama
    if chosen_idx == -1:
        for m in RE_HEADING_BAB1_SHORT.finditer(upper_text):
            idx = m.start()
            tail = text[m.end():m.end() + 40]
            dot_ratio = tail.count('.') / max(len(tail), 1)
            is_toc_entry = dot_ratio > 0.3 or bool(RE_TOC_ENTRY_END.match(tail[:15]))
            if not is_toc_entry:
                chosen_idx = idx
                break

    if chosen_idx != -1 and chosen_idx < len(text) * 0.4:
        text = text[chosen_idx:]
    elif exclude_abstract:
        # Jika BAB 1 tidak ditemukan (chosen_idx = -1), kita cari bagian Abstrak dan hapus secara spesifik (untuk tipe jurnal).
        # Cari dari awal. Jika ada ABSTRAK / ABSTRACT, cari kata kunci akhir atau paragraf selanjutnya.
        m_abs = re.search(r'\b(?:ABSTRAK|ABSTRACT)\b', upper_text)
        if m_abs and m_abs.start() < len(text) * 0.3:
            # Cari akhir abstrak (bisa berupa "KATA KUNCI:", "KEYWORDS:", atau "1. PENDAHULUAN" / "1. INTRODUCTION")
            start_abs = m_abs.start()
            end_abs = -1
            m_end = re.search(r'\b(?:KATA KUNCI|KEYWORDS|PENDAHULUAN|INTRODUCTION)\b', upper_text[start_abs + 10:])
            if m_end:
                # Potong teks dari awal sampai KATA KUNCI (kita asumsikan setelah kata kunci adalah teks asli yang dicek)
                # Atau jika itu Pendahuluan, potong sampai pendahuluan
                # Lebih aman: hapus blok abstraknya.
                end_abs = start_abs + 10 + m_end.end()
            
            if end_abs != -1 and end_abs - start_abs < 3000:
                text = text[:start_abs] + text[end_abs:]


    # [2] Exclude Bibliography — dilakukan di awal pada teks raw via
    # _bibliography_cut (heading baris-utuh); blok lama berbasis rfind bebas
    # dihapus karena memotong ekor dokumen saat frasa disebut di body.

    # [3] Exclude Quotes — QUOTE INTELLIGENCE (diperbarui 26 Sep)
    # Versi lama menghapus SEMUA kutipan tanpa pandang bulu -> kutipan TANPA
    # atribusi (disalin mentah) ikut hilang = false negative. Sekarang:
    #   - Kutipan yang DISITASI (ada "(Smith, 2024)"/"menurut Smith (2024)") -> dihapus
    #     (praktik akademik sah, sama seperti kebijakan Turnitin "exclude quotes").
    #   - Kutipan TANPA sitasi -> TETAP dihitung (indikasi penyalinan).
    if exclude_quotes:
        try:
            from .quote_intelligence import split_quotes_by_citation
        except ImportError:
            try:
                from quote_intelligence import split_quotes_by_citation
            except ImportError:
                split_quotes_by_citation = None

        if split_quotes_by_citation is not None:
            qs = split_quotes_by_citation(text)
            _spans = qs.get("cited_spans") or []
            if _spans:
                # Hapus berdasarkan posisi persis kutipan yang disitasi.
                # (text.replace berbasis teks ikut menghapus kutipan tak
                # bersitasi yang teksnya identik dengan kembarannya.)
                _kept_end = len(text) + 1
                for _a, _b in sorted(set(_spans), reverse=True):
                    if _b > _kept_end:
                        continue
                    text = text[:_a] + " " + text[_b:]
                    _kept_end = _a
            else:
                for cited in qs.get("cited", []):
                    for pat in (f'"{cited}"', f'“{cited}”'):
                        if pat in text:
                            text = text.replace(pat, ' ', 1)
        else:
            # Fallback perilaku lama bila modul tidak tersedia
            text = RE_STRAIGHT_QUOTES.sub('', text)
            text = RE_SMART_QUOTES.sub('', text)

    return text

def get_sentences(text):
    text = RE_NEWLINES.sub('. ', text)
    sentences = RE_SENTENCE_SPLIT.split(text)
    return [s.strip() for s in sentences if len(s.split()) >= 5]