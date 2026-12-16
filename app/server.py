import os
import sys
import time
import uuid
import json
import hashlib
import secrets
import urllib3
import glob
import re
import warnings
from dotenv import load_dotenv

# --- SILENCE NOISY LIBRARIES (stderr redirect) ---
# Banyak library (requests, transformers, primp) mencetak warning ke stderr
# yang tidak tertangkap oleh logging.basicConfig(). Redirect sementara saat import.
_devnull = open(os.devnull, 'w')
_old_stderr = sys.stderr

def silence_stderr():
    sys.stderr = _devnull

def restore_stderr():
    sys.stderr = _old_stderr

# Nonaktifkan peringatan SSL & library noise
silence_stderr()
try:
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    warnings.filterwarnings("ignore", category=urllib3.exceptions.InsecureRequestWarning)
    try:
        import requests.packages.urllib3.exceptions
        requests.packages.urllib3.disable_warnings(requests.packages.urllib3.exceptions.InsecureRequestWarning)
        warnings.filterwarnings("ignore", category=requests.packages.urllib3.exceptions.InsecureRequestWarning)
    except Exception:
        pass
    warnings.filterwarnings("ignore", category=RuntimeWarning, message=".*duckduckgo_search.*")
    warnings.filterwarnings("ignore", category=RuntimeWarning, message=".*renamed to.*")
finally:
    restore_stderr()

# Load API keys from .env file FIRST before anything else uses them
load_dotenv()

from flask import Flask, render_template, request, jsonify, send_file, session, g
from werkzeug.utils import secure_filename
import threading
import subprocess
# Import engine dengan stderr dibungkam (SentenceTransformers & PyMuPDF sangat berisik saat import)
silence_stderr()
try:
    from engine.extractor import extract_text_auto, get_sentences
    from engine.web_scraper import get_candidate_urls, scrape_all_candidates
    from engine.shingling import calculate_similarity, SimilarityCalculator
    from engine.pdf_generator import generate_report_pdf
    from engine.supabase_client import save_job_status_supabase, get_job_status_supabase, cleanup_old_jobs_supabase
    from engine.student_repo import (
        save_document as student_repo_save,
        check_against_repository as student_repo_check,
        repository_stats as student_repo_stats,
        is_enabled as student_repo_enabled,
    )
finally:
    restore_stderr()

app = Flask(__name__)

# PROMETHEUS METRICS
_metric_total_docs = 0
_metric_total_errors = 0
_metric_processing_time = 0.0

@app.route('/health')
def health():
    # Minimalkan kebocoran info ke publik: hanya status hidup/mati.
    return jsonify({'status': 'ok'})


@app.route('/metrics')
def metrics():
    _metrics_token = os.environ.get('METRICS_TOKEN', '')
    if _metrics_token and not secrets.compare_digest(request.headers.get('X-Metrics-Token', ''), _metrics_token):
        return jsonify({'error': 'Unauthorized'}), 401
    # Phase 4 #4: Tambahkan monitoring dan observability stack
    # [FITUR TURNITIN 26 Sep] Statistik repositori paper internal ikut diekspos
    # agar operator bisa memantau pertumbuhan indeks (seperti dashboard Turnitin).
    try:
        repo_stats = student_repo_stats()
    except Exception:
        repo_stats = {"documents": 0, "total_words": 0}
    lines = [
        "# HELP plagiarism_total_documents Total dokumen diproses",
        "# TYPE plagiarism_total_documents counter",
        f"plagiarism_total_documents {_metric_total_docs}",
        "# HELP plagiarism_total_errors Total error saat pemrosesan",
        "# TYPE plagiarism_total_errors counter",
        f"plagiarism_total_errors {_metric_total_errors}",
        "# HELP plagiarism_processing_time_seconds Total durasi waktu proses (detik)",
        "# TYPE plagiarism_processing_time_seconds counter",
        f"plagiarism_processing_time_seconds {_metric_processing_time}",
        "# HELP plagiarism_internal_repo_documents Dokumen di repositori paper internal",
        "# TYPE plagiarism_internal_repo_documents gauge",
        f"plagiarism_internal_repo_documents {repo_stats.get('documents', 0)}",
        "# HELP plagiarism_internal_repo_words Total kata di repositori paper internal",
        "# TYPE plagiarism_internal_repo_words gauge",
        f"plagiarism_internal_repo_words {repo_stats.get('total_words', 0)}",
    ]
    from flask import Response
    return Response("\n".join(lines), mimetype="text/plain")

# Redam log akses HTTP Werkzeug (mis. "GET /status/... 200" tiap detik dari polling
# frontend) agar terminal tidak dibanjiri. Hanya tampilkan WARNING ke atas; error asli
# tetap terlihat. Log progres proses (print [!]/[API]) tidak terpengaruh.
import logging
# Set root logger ke WARNING agar semua library pihak ketiga (termasuk ddgs, primp, transformers, dll) diam/bungkam.
logging.basicConfig(level=logging.WARNING, format='%(asctime)s [%(levelname)s] %(message)s')
logger = logging.getLogger(__name__)

# Nyalakan level INFO KHUSUS untuk kode internal aplikasi kita sendiri
logger.setLevel(logging.INFO)
logging.getLogger('engine').setLevel(logging.INFO)
logging.getLogger('app').setLevel(logging.INFO)

logging.getLogger('werkzeug').setLevel(logging.WARNING)
# Security: Generate secure secret key for sessions
app.config['SECRET_KEY'] = os.environ.get('FLASK_SECRET_KEY') or secrets.token_hex(32)
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
# [AUDIT FIX 26 Sep] Cookie Secure: hanya dikirim via HTTPS saat tidak di localhost.
# Di localhost (HTTP polos) flag ini dimatikan agar sesi tetap bekerja untuk pengembangan.
_is_local = os.environ.get('FLASK_ENV', '').lower() == 'development' or os.environ.get('ALLOW_INSECURE_COOKIE', '0') == '1'
app.config['SESSION_COOKIE_SECURE'] = not _is_local
# Gunakan absolute path agar direktori selalu berada di dalam folder app/ 
base_dir = os.path.dirname(os.path.abspath(__file__))
app.config['UPLOAD_FOLDER'] = os.path.join(base_dir, 'uploads')
app.config['REPORT_FOLDER'] = os.path.join(base_dir, 'reports')
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024 # 16MB max

# Rate limiting: max 10 upload per IP per menit
RATE_LIMIT_WINDOW = 60  # detik
RATE_LIMIT_MAX_REQUESTS = 10
_rate_limit_db = {}
_rate_limit_lock = threading.Lock()


os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)
os.makedirs(app.config['REPORT_FOLDER'], exist_ok=True)

def get_frozen_path(original_filename, doc_hash):
    """Mencari atau membuat path frozen corpus yang ramah dibaca manusia (memuat nama file + hash)."""
    frozen_dir = os.path.join(base_dir, "frozen_corpus")
    os.makedirs(frozen_dir, exist_ok=True)
    
    matches = glob.glob(os.path.join(frozen_dir, f"*{doc_hash}.json"))
    if matches:
        return sorted(matches)[0]  # deterministik (urutan glob tidak stabil)
        
    safe_name = re.sub(r'[^\w\-]', '_', os.path.splitext(original_filename)[0])
    safe_name = re.sub(r'_+', '_', safe_name).strip('_')[:35]
    if not safe_name:
        safe_name = "doc"
    return os.path.join(frozen_dir, f"web_{safe_name}_{doc_hash}.json")

def cleanup_old_files(max_age_hours=2):
    """Menghapus file upload & laporan lama (> 2 jam) agar disk tetap bersih & efisien"""
    now = time.time()
    cutoff = now - (max_age_hours * 3600)
    cleaned_count = 0
    for folder in [app.config['UPLOAD_FOLDER'], app.config['REPORT_FOLDER']]:
        if not os.path.exists(folder): continue
        for fname in os.listdir(folder):
            fpath = os.path.join(folder, fname)
            if os.path.isfile(fpath):
                try:
                    if os.path.getmtime(fpath) < cutoff:
                        os.remove(fpath)
                        cleaned_count += 1
                except Exception:
                    pass
    if cleaned_count > 0:
        logger.info(f"Cleanup: {cleaned_count} file temporary lama (> {max_age_hours} jam) di uploads/reports berhasil dibersihkan.")

# Purge file temporary lama (dibatasi maks 2 jam) saat server startup
cleanup_old_files(2)

# Store results in memory
results_db = {}
RESULTS_DB_LOCK = threading.Lock()
MAX_RESULTS_DB_SIZE = 50
RESULTS_DB_TTL_HOURS = 2

def periodic_cleanup_task():
    """Background task untuk membersihkan results_db dan file temporary lama."""
    while True:
        try:
            time.sleep(1800)  # Tiap 30 menit
            
            # 1. Bersihkan file lama (> 2 jam)
            cleanup_old_files(2)
            
            # 2. Bersihkan results_db (TTL eviction)
            cutoff = time.time() - (RESULTS_DB_TTL_HOURS * 3600)
            with RESULTS_DB_LOCK:
                to_delete = []
                for k, v in results_db.items():
                    if v.get('timestamp', 0) < cutoff:
                        to_delete.append(k)
                for k in to_delete:
                    del results_db[k]
                if to_delete:
                    logger.info(f"Cleanup: {len(to_delete)} sesi usang (> {RESULTS_DB_TTL_HOURS} jam) dihapus dari memory.")

            # 3. Bersihkan job lama di Supabase (fungsi sudah ada sejak lama
            # tetapi tidak pernah dipanggil — retensi result_json tak terbatas).
            cleanup_old_jobs_supabase(24)
        except Exception as e:
            logger.info(f"Error in periodic cleanup: {e}")

cleanup_thread = threading.Thread(target=periodic_cleanup_task, daemon=True)
cleanup_thread.start()

# Jumlah probe dihitung di process_document dengan formula yang PERSIS sama
# dengan run_test_groundtruth.py: max(180, min(200, int(len(sentences)/2.5))).
# (Variabel INTERNET_MAX_PROBES versi lama tidak pernah dipakai jalur mana pun
# — hanya muncul di log — sehingga dihapus; log kini mencetak nilai aktual.)


# Global semaphore: batasi maks 2 dokumen diproses BERSAMAAN.
# PERBAIKAN AUDIT 26 Sep: versi lama mendeklarasikan semaphore tapi TIDAK PERNAH
# di-acquire (dead code) — 10 upload/menit = 10 thread paralel, masing-masing memuat
# model semantic ~500MB -> risiko OOM. Sekarang benar-benar dipakai di process_document.
# Nilai 2: aman untuk GPU 4GB / RAM 8GB; antrean tambahan hanya menunggu, bukan gagal.
_MAX_CONCURRENT_JOBS = int(os.environ.get("MAX_CONCURRENT_JOBS", "2"))
try:
    _SEMANTIC_MAX_SOURCES = int(os.environ.get("SEMANTIC_MAX_SOURCES", "0")) or None
except (TypeError, ValueError):
    _SEMANTIC_MAX_SOURCES = None
_CONCURRENCY_SEMAPHORE = threading.Semaphore(_MAX_CONCURRENT_JOBS)


def process_document(file_id, filepath, original_filename, exclude_quotes=True, exclude_biblio=True, exclude_small=False, use_semantic=False, force_scrape=False, exclude_abstract=True, small_match_words=0):
    def set_progress(pct, msg):
        # Snapshot di dalam lock, POST Supabase (jaringan, bisa lambat) di LUAR
        # lock — sebelumnya lock global tertahan selama POST+retry pada setiap
        # tick progress sehingga /status & /cancel ikut membeku.
        supa_args = None
        with RESULTS_DB_LOCK:
            if file_id in results_db:
                entry = results_db[file_id]
                entry['progress'] = pct
                entry['message'] = msg
                supa_args = (entry.get('session_id', ''), entry.get('status', 'processing'), pct, msg)
        if supa_args is not None:
            save_job_status_supabase(file_id, *supa_args)

    global _metric_total_docs, _metric_total_errors, _metric_processing_time
    start_time_process = time.time()
    def check_cancelled():
        with RESULTS_DB_LOCK:
            entry = results_db.get(file_id, {})
            if entry.get('cancel_requested'):
                entry['status'] = 'cancelled'
                entry['message'] = 'Proses dibatalkan oleh pengguna.'
                logger.info(f"PROSES DIBATALKAN USER: {file_id}")
                return True
            return False

    # [AUDIT FIX 26 Sep] Antrean konkurensi: tunggu slot kosong (maks 2 job paralel).
    # Non-blocking check dulu agar pesan antrean muncul tanpa menahan worker lain.
    if not _CONCURRENCY_SEMAPHORE.acquire(blocking=False):
        set_progress(2, "Menunggu antrean (server sedang memproses dokumen lain)...")
        logger.info(f"Job {file_id} menunggu slot konkurensi...")
        _CONCURRENCY_SEMAPHORE.acquire()
    try:
        set_progress(5, "Mengekstrak teks dari dokumen...")
        logger.info(f"Mulai ekstraksi teks dari: {filepath}")
        extraction_result = extract_text_auto(filepath, exclude_quotes, exclude_biblio, return_hidden=True, exclude_abstract=exclude_abstract)
        doc_text, manipulation_warnings, raw_text, hidden_spans = extraction_result
        sentences = get_sentences(doc_text)
        if check_cancelled(): return

        # ===== METODOLOGI IDENTIK GROUNDTRUTH =====
        # Korpus skoring = hasil scrape KHUSUS dokumen ini (terkurasi & relevan), PERSIS
        # seperti run_test_groundtruth.py. Bank TIDAK dijadikan basis korpus (bank mentah
        # 17k sumber bikin over-counting). Bank turun peran jadi CACHE di dalam
        # scrape_all_candidates: URL yang sudah pernah diunduh diambil instan (skip
        # download), sumber baru otomatis ditambahkan (auto-freeze). Ini mempercepat
        # tanpa mengubah komposisi korpus vs metodologi groundtruth.
        def ddg_progress(completed, total):
            pct = 5 + int((completed / total) * 45)  # 5% -> 50%
            set_progress(pct, f"Mencari sumber di internet ({completed}/{total})...")

        logger.info("Mencari kandidat sumber (metodologi groundtruth, probe adaptif 180-200)...")

        # FROZEN CACHE (key = hash ISI teks, bukan nama file): PDF sama persis -> baca
        # korpus beku -> skor identik tiap run (hilangkan variasi jaringan 0-2%). PDF
        # yang isinya diparafrase -> teks beda -> hash beda -> dianggap dokumen BARU ->
        # scrape ulang. Reuse dir frozen_corpus/ yang sama dgn run_test_groundtruth.
        doc_hash = hashlib.md5(doc_text.encode("utf-8")).hexdigest()[:16]
        frozen_path = get_frozen_path(original_filename, doc_hash)
        corpus = None
        existing_corpus = {}
        if os.path.exists(frozen_path):
            try:
                with open(frozen_path, encoding="utf-8") as f:
                    existing_corpus = json.load(f)
            except Exception as e:
                logger.info(f"Gagal baca frozen ({e}).")
                existing_corpus = {}

        # [FITUR TURNITIN 26 Sep] Cek repositori paper internal SEBELUM scrape internet.
        # Ini setara "Student Paper Repository" Turnitin: dokumen yang pernah di-submit
        # ke sistem ini dibandingkan silang secara instan tanpa jaringan.
        internal_matches = {}
        if student_repo_enabled():
            try:
                internal_matches = student_repo_check(doc_hash, doc_text)
                if internal_matches:
                    logger.info(f"[StudentRepo] {len(internal_matches)} kecocokan internal ditemukan.")
            except Exception as sr_e:
                logger.warning(f"[StudentRepo] Gagal cek repositori: {sr_e}")

        if not force_scrape and existing_corpus:
            corpus = existing_corpus.copy()
            # [FITUR TURNITIN] Kecocokan internal tetap digabungkan walau korpus beku
            # dipakai — repositori paper internal terus bertambah seiring submission,
            # jadi korpus beku lama bisa belum memuat dokumen yang baru di-submit.
            if internal_matches:
                corpus.update(internal_matches)
            set_progress(85, "Memuat korpus beku (dokumen sudah pernah dicek)...")
            logger.info(f"KORPUS BEKU dimuat: {len(corpus)} sumber "
                        f"({len(internal_matches)} internal ditambahkan).")

        if corpus is None:
            if force_scrape:
                logger.info(f"FORCE SCRAPE: Memperluas korpus ({len(existing_corpus)} sumber eksis) dengan live scraping internet...")
            # PERSIS formula run_test_groundtruth.py:90 — sebelumnya
            # max(200, min(200, …)) yang selalu 200 dan divergen dari validasi
            # untuk dokumen <±450 kalimat.
            adaptive_probes = max(180, min(200, int(len(sentences) / 2.5)))
            logger.info(f"ADAPTIVE SAMPLING: {adaptive_probes} probes untuk {len(sentences)} kalimat...")
            urls, preloaded_corpus = get_candidate_urls(sentences, max_probes=adaptive_probes, progress_cb=ddg_progress)

            def scrape_progress(completed, total, speed="0 KB/s"):
                pct = 50 + int((completed / total) * 35)  # 50% -> 85%
                if total == 0: pct = 85
                speed_text = f" ({speed})" if speed != "0 KB/s" else ""
                set_progress(pct, f"Mengunduh isi sumber ({completed}/{total}){speed_text}...")

            logger.info(f"Mengunduh teks dari {len(urls)} kandidat (bank dipakai sbg cache)...")
            new_scraped = scrape_all_candidates(urls, preloaded_corpus, progress_cb=scrape_progress)
            
            # [FIX ANTI-SKOR NAIK] Korpus tidak boleh diakumulasi dari run-run sebelumnya.
            # Setiap run live scraping menghasilkan korpus representatif untuk sesi itu.
            # Menggabungkan existing_corpus secara kumulatif menyebabkan korpus membesar tak
            # terbatas (3000 -> 3500 -> 4000 -> 4500) sehingga skor overlap terus naik tiap dicek ulang.
            corpus = {}
            if internal_matches:
                corpus.update(internal_matches)
            corpus.update(new_scraped)
            logger.info(f"Korpus terkurasi total utk dokumen ini: {len(corpus)} sumber "
                        f"({len(new_scraped)} baru/live, {len(internal_matches)} internal).")
            try:
                # Atomic write: tulis ke file temp dulu, lalu rename
                frozen_tmp = frozen_path + ".tmp." + secrets.token_hex(4)
                with open(frozen_tmp, "w", encoding="utf-8") as f:
                    json.dump(corpus, f, ensure_ascii=False)
                os.replace(frozen_tmp, frozen_path)
                logger.info(f"Korpus DIBEKUKAN & DIPERBARUI: {os.path.basename(frozen_path)} ({len(corpus)} total sumber).")
            except Exception as e:
                logger.info(f"Gagal simpan frozen: {e}")

        if check_cancelled(): return
        set_progress(85, "Menghitung kemiripan (Algoritma N-Gram)...")
        logger.info(f"Menghitung similaritas dengan algoritma N-Gram Shingling...")
        # PARAMETER IDENTIK GROUNDTRUTH: hanya semantic_threshold="auto". TANPA
        # semantic_max_sources/min_source_overlap -> engine berperilaku persis seperti
        # run_test_groundtruth.py, sehingga skor dokumen tervalidasi konsisten saat
        # dites di localhost (korpus sama-sama terkurasi, bukan bank mentah).
        
        # [FITUR 26 Sep] Teruskan identitas dokumen untuk self-exclusion
        # (kecualikan submission lama dokumen yang sama dari perhitungan).
        calc = SimilarityCalculator(doc_text, corpus, current_filename=original_filename, current_hash=doc_hash)
        calc.set_exclude_small(exclude_small)
        calc.set_small_match_words(small_match_words)
        calc.set_semantic(use_semantic, threshold="auto", max_sources=_SEMANTIC_MAX_SOURCES)
        calc.set_cancel_callback(check_cancelled)
        sorted_sources, total_similarity, plagiarized_sentences = calc.calculate()
        if check_cancelled(): return

        # --- SKOR KEDUA: "fooled" (hidden text lolos) ---
        # Hanya dihitung jika ada manipulasi (hidden spans terdeteksi). Menggunakan
        # korpus yang SAMA, hanya teksnya berbeda (raw_text = termasuk hidden text).
        # calculate_similarity cuma n-gram matching di memori -> tambah 1-2 detik saja.
        fooled_similarity = None
        if raw_text and raw_text.strip() != doc_text.strip():
            # Skor kedua adalah informasi tambahan — kegagalannya (mis. CUDA
            # error) tidak boleh membuang hasil utama yang sudah dihitung.
            try:
                logger.info(f"Menghitung skor kedua (jika hidden text lolos)...")
                _, fooled_sim, _ = calculate_similarity(
                    raw_text, corpus, exclude_small, use_semantic=use_semantic,
                    semantic_threshold="auto", semantic_max_sources=10, small_match_words=small_match_words)
                fooled_similarity = round(fooled_sim)
                logger.info(f"Skor tertipu (hidden text lolos): {fooled_similarity}%")
            except Exception as fooled_e:
                logger.warning(f"Skor kedua gagal dihitung (hasil utama tetap disimpan): {fooled_e}")

        # [FITUR 26 Sep] Matched text snippets: pasangan teks dokumen vs sumber
        # agar pengguna bisa verifikasi sendiri (seperti tampilan side-by-side Turnitin).
        matched_snippets = []
        try:
            # Pasangan dokumen-vs-sumber diekstrak dari plagiarized_sentences yang
            # sudah dihitung (data tersedia) — tidak dihitung ulang, menghindari
            # duplikasi logika matching.
            for ps in (plagiarized_sentences or [])[:10]:
                if ps.get('matched_text'):
                    matched_snippets.append({
                        'document_text': ps.get('text', '')[:400],
                        'source_text': ps.get('matched_text', '')[:400],
                        'similarity': round(ps.get('similarity_score', 0) * 100, 1) if ps.get('similarity_score') else None,
                        'source_url': ps.get('matched_source', ''),
                        'method': ps.get('detection_method', 'ngram'),
                    })
        except Exception as ms_e:
            logger.debug("Matched snippets gagal: %s", ms_e)

        data = {
            'filename': re.sub(r'\.(pdf|docx|doc)$', '', original_filename, flags=re.I),
            'small_match_words': small_match_words,
            # Teks dokumen bersih untuk document viewer di laporan HTML.
            'doc_text': doc_text,
            'total_similarity': round(total_similarity),
            'ngram_similarity': round(getattr(calc, 'ngram_similarity', total_similarity), 2),
            'semantic_similarity': round(getattr(calc, 'semantic_similarity', 0.0), 2),
            'raw_similarity': round(getattr(calc, 'raw_similarity', total_similarity), 2),
            'sources': sorted_sources,
            'plagiarized_sentences': plagiarized_sentences,
            'manipulation_warnings': manipulation_warnings,
            'fooled_similarity': fooled_similarity,
            'hidden_spans': hidden_spans if hidden_spans else [],
            # [FITUR 26 Sep] Data baru untuk laporan:
            'section_scores': getattr(calc, 'section_scores', []),       # skor per bab
            'matched_snippets': matched_snippets,                        # teks side-by-side
            'self_excluded_sources': getattr(calc, 'excluded_self_sources', []),  # self-exclusion
        }
        
        set_progress(95, "Membangun Laporan PDF...")
        logger.info(f"Membangun PDF Report...")
        report_pdf_path = os.path.join(app.config['REPORT_FOLDER'], f"{file_id}_report.pdf")
        try:
            generate_report_pdf(filepath, report_pdf_path, data)
        except Exception as pdf_e:
            # PDF adalah artefak unduhan; kegagalannya tidak boleh membuang
            # hasil skor yang sudah selesai (data tetap tersimpan di bawah).
            logger.warning(f"Gagal membuat PDF laporan (data hasil tetap disimpan): {pdf_e}")
            data['pdf_error'] = str(pdf_e)[:200]
        
        # [AUDIT FIX 26 Sep] Metrics benar-benar di-increment (sebelumnya selalu 0 —
        # /metrics melaporkan data palsu). Waktu proses dihitung dari start_time_process.
        _metric_total_docs += 1
        _metric_processing_time += (time.time() - start_time_process)

        results_db[file_id].update({
            'status': 'completed',
            'progress': 100,
            'message': 'Selesai.',
            'data': data
        })
        save_job_status_supabase(file_id, results_db[file_id].get('session_id', ''), 'completed', 100, 'Selesai.', data)
        try:
            result_json_path = os.path.join(app.config['REPORT_FOLDER'], f"{file_id}_result.json")
            with open(result_json_path, "w", encoding="utf-8") as f:
                json.dump({'status': 'completed', 'data': data, 'session_id': results_db[file_id].get('session_id')}, f, ensure_ascii=False)
        except Exception as e:
            logger.info(f"Gagal simpan cache JSON laporan: {e}")
            
        # [FITUR TURNITIN 26 Sep] Simpan dokumen ke repositori internal agar submission
        # berikutnya bisa dibandingkan (setara student paper repository Turnitin).
        if student_repo_enabled():
            try:
                student_repo_save(doc_hash, original_filename, doc_text)
            except Exception as sr_e:
                logger.warning(f"[StudentRepo] Gagal menyimpan: {sr_e}")

        # [MEMORY CLEANUP] Paksa Garbage Collector berjalan agar RAM dikembalikan ke Windows
        import gc
        del corpus
        gc.collect()
        
        logger.info(f"Selesai. Hasil: {total_similarity}%")
    except Exception as e:
        # [AUDIT FIX 26 Sep] traceback.print_exc() mencetak path internal absolut ke
        # stdout/log. logger.exception mencatat stack trace yang sama lewat sistem log
        # (bisa dimatikan/di-filter di produksi) tanpa bocor ke console publik.
        logger.exception("Process document gagal: %s", e)
        global _metric_total_errors
        _metric_total_errors += 1
        if file_id in results_db:
            results_db[file_id].update({
                'status': 'error',
                'message': str(e)
            })
        else:
            results_db[file_id] = {
                'status': 'error',
                'message': str(e)
            }
    finally:
        # [AUDIT FIX 26 Sep] WAJIB dilepas apapun hasilnya (sukses/gagal/cancel),
        # jika tidak slot akan habis dan seluruh job berikutnya menggantung selamanya.
        try:
            _CONCURRENCY_SEMAPHORE.release()
        except ValueError:
            pass  # double-release guard (tidak seharusnya terjadi)

# (semaphore dipindah ke atas process_document — lihat deklarasi di bawah)

@app.errorhandler(413)
def handle_request_too_large(e):
    # MAX_CONTENT_LENGTH: tanpa handler ini Flask membalas HTML yang memecah
    # pemanggilan .json() di frontend menjadi pesan generik.
    return jsonify({'error': 'Ukuran file melebihi batas 16 MB.'}), 413


@app.before_request
def csrf_protect():
    # Nonce CSP per-request untuk blok <script> inline (lihat add_security_headers).
    g.csp_nonce = secrets.token_urlsafe(16)
    # Pastikan sesi selalu memiliki csrf_token
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_hex(32)
    # Validasi CSRF wajib untuk setiap request mutasi POST
    if request.method == "POST":
        token = request.headers.get("X-CSRFToken") or request.form.get("csrf_token")
        expected_token = session.get("csrf_token")
        if not token or not expected_token or not secrets.compare_digest(token, expected_token):
            return jsonify({'error': 'CSRF token validation failed'}), 403

@app.route('/csrf-token', methods=['GET'])
def get_csrf_token():
    """Endpoint untuk API automation / CLI batch runner mengambil token sesi."""
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_hex(32)
    return jsonify({'csrf_token': session['csrf_token']})

@app.context_processor
def inject_csrf_token():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_hex(32)
    return dict(csrf_token=session["csrf_token"], csp_nonce=getattr(g, "csp_nonce", ""))

@app.after_request
def add_security_headers(response):
    # H-S3 & H-F2 Fix: Security headers (HSTS, CSP, X-Frame, X-Content-Type)
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['X-Frame-Options'] = 'SAMEORIGIN'
    response.headers['X-XSS-Protection'] = '1; mode=block'
    response.headers['Referrer-Policy'] = 'strict-origin-when-cross-origin'
    response.headers['Strict-Transport-Security'] = 'max-age=31536000; includeSubDomains'
    # CSP script-src kini nonce-based (audit 2026-12-14): handler inline sudah
    # diganti delegasi event [data-action], blok <script> membawa nonce
    # per-request. 'unsafe-eval' tetap dihapus. style-src masih 'unsafe-inline'
    # (atribut style & blok <style>) — utang teknis yang tersisa.
    _nonce = getattr(g, 'csp_nonce', '')
    _script_src = f"'self' 'nonce-{_nonce}' https://fonts.googleapis.com" if _nonce else "'self' 'unsafe-inline' https://fonts.googleapis.com"
    response.headers['Content-Security-Policy'] = (
        "default-src 'self'; "
        f"script-src {_script_src}; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com; "
        "img-src 'self' data:; "
        "object-src 'none'; "
        "base-uri 'self'; "
        "frame-ancestors 'self'"
    )
    return response

@app.route('/')
def index():
    return render_template('index.html')

def _count_frozen_sources(path):
    """Hitung kemunculan penanda '"http' via mmap (tanpa memuat file puluhan MB ke RAM)."""
    import mmap

    count = 0
    with open(path, "rb") as f:
        mm = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
        try:
            pos = mm.find(b'"http')
            while pos != -1:
                count += 1
                pos = mm.find(b'"http', pos + 5)
        finally:
            mm.close()
    return count


@app.route('/check_frozen', methods=['POST'])
def check_frozen():
    """Cek apakah file yang di-drop sudah memiliki korpus beku (frozen corpus).
    Endpoint super instan: cek nama -> jika cocok langsung return (<1ms),
    jika tidak cocok baru ekstrak teks & hash (fallback)."""
    # [AUDIT FIX 26 Sep] Rate limit endpoint ini: fallback-nya menulis file sementara
    # ke disk untuk ekstraksi teks. Tanpa batas, penyerang bisa membanjiri disk.
    # Batas lebih longgar dari /upload (30/menit) karena endpoint ini dipanggil
    # otomatis setiap kali user memilih file (bukan submit).
    client_ip = get_client_ip()
    allowed, remaining = _check_rate_limit(client_ip, max_requests=30, window=60)
    if not allowed:
        return jsonify({'exists': False, 'error': f'Rate limit terlampaui. Coba lagi dalam {remaining} detik.'}), 429

    if 'file' not in request.files:
        return jsonify({'exists': False})
    file = request.files['file']
    ext = file.filename.lower()
    if not (ext.endswith('.pdf') or ext.endswith('.docx') or ext.endswith('.doc')):
        return jsonify({'exists': False})

    # 1. FAST PRE-CHECK: Cek instan via nama file di folder frozen_corpus (<1 ms)
    frozen_dir = os.path.join(base_dir, "frozen_corpus")
    safe_name = re.sub(r'[^\w\-]', '_', os.path.splitext(file.filename)[0])
    # Panjang truncasi diselaraskan dengan get_frozen_path (35) agar fast-path
    # dan jalur hash menunjuk himpunan file yang sama.
    safe_name = re.sub(r'_+', '_', safe_name).strip('_')[:35]
    if safe_name and os.path.exists(frozen_dir):
        fast_matches = glob.glob(os.path.join(frozen_dir, f"web_{safe_name}*.json"))
        # Fast-match hanya bila TUNGGAL: beberapa file dengan prefix nama sama
        # tetapi hash berbeda tidak boleh diklaim frozen dari hit pertama
        # (glob) — kasus itu jatuh ke jalur hash di bawah.
        if len(fast_matches) == 1:
            target_file = fast_matches[0]
            try:
                corpus_size = _count_frozen_sources(target_file)
                logger.info(f"FAST CHECK_FROZEN HIT (<1ms): {os.path.basename(target_file)}")
                return jsonify({'exists': True, 'corpus_size': corpus_size, 'hash': 'fast_match'})
            except Exception:
                pass

    # 2. FALLBACK: Simpan sementara untuk ekstraksi & hash jika nama tidak cocok
    tmp_path = os.path.join(app.config['UPLOAD_FOLDER'], f"_check_{uuid.uuid4().hex[:8]}{os.path.splitext(file.filename)[1]}")
    try:
        # Magic-byte check sama seperti /upload (sebelumnya tidak ada di sini).
        _header = file.read(4) if hasattr(file, "read") else b""
        try:
            file.stream.seek(0)
        except Exception:
            pass
        if not (_header.startswith(b'%PDF') or _header.startswith(b'PK\x03\x04') or _header.startswith(b'\xd0\xcf\x11\xe0')):
            return jsonify({'exists': False})
        file.save(tmp_path)
        doc_text, _ = extract_text_auto(tmp_path, exclude_quotes=True, exclude_biblio=True)
        doc_hash = hashlib.md5(doc_text.encode("utf-8")).hexdigest()[:16]
        frozen_path = get_frozen_path(file.filename, doc_hash)
        exists = os.path.exists(frozen_path)
        corpus_size = 0
        if exists:
            try:
                corpus_size = _count_frozen_sources(frozen_path)
            except Exception:
                pass
        return jsonify({'exists': exists, 'corpus_size': corpus_size, 'hash': doc_hash})
    except Exception as e:
        logger.warning(f"check_frozen fallback gagal: {e}")
        return jsonify({'exists': False, 'error': 'Gagal memeriksa file.'})
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass


def get_client_ip():
    """Rate limiting dengan proper IP extraction.

    [AUDIT FIX 26 Sep] X-Forwarded-For hanya dipercaya bila TRUST_PROXY=1.
    Versi lama mempercayai XFF setiap kali remote_addr adalah localhost — saat
    server diakses langsung (bukan lewat reverse proxy), header XFF bisa DIPALSUKAN
    oleh klien untuk bypass rate limit sepenuhnya.
    Saat TRUST_PROXY=1, ambil elemen TERAKHIR yang ditambahkan proxy tepercaya
    (bukan [0] yang bisa disuntik klien)."""
    if os.environ.get('TRUST_PROXY', '0') == '1':
        forwarded = request.headers.get("X-Forwarded-For")
        if forwarded:
            # Proxy tepercaya menambahkan IP klien di paling KANAN.
            return forwarded.split(',')[-1].strip()
    return request.remote_addr or 'unknown'

def _check_rate_limit(ip, max_requests=None, window=None):
    """Check rate limit for IP. Returns (allowed, remaining_time).
    [AUDIT FIX 26 Sep] Parameter opsional agar endpoint berbeda bisa punya batas
    berbeda (mis. /check_frozen 30/menit, /upload 10/menit) tanpa DB terpisah."""
    max_req = max_requests if max_requests is not None else RATE_LIMIT_MAX_REQUESTS
    win = window if window is not None else RATE_LIMIT_WINDOW
    now = time.time()
    with _rate_limit_lock:
        # Key gabungan (ip, batas) agar kebijakan berbeda tidak saling mengganggu
        key = f"{ip}|{max_req}|{win}"
        if key not in _rate_limit_db:
            _rate_limit_db[key] = []
        _rate_limit_db[key] = [t for t in _rate_limit_db[key] if now - t < win]
        if len(_rate_limit_db[key]) >= max_req:
            oldest = _rate_limit_db[key][0]
            remaining = int(win - (now - oldest)) + 1
            return False, remaining
        _rate_limit_db[key].append(now)
        return True, 0

@app.route('/upload', methods=['POST'])
def upload_file():
    if 'file' not in request.files:
        return jsonify({'error': 'No file part'}), 400
    
    # Rate limiting: gunakan remote_addr langsung, bukan X-Forwarded-For (bisa dipalsukan)
    client_ip = get_client_ip()
    allowed, remaining = _check_rate_limit(client_ip)
    if not allowed:
        return jsonify({'error': f'Rate limit terlampaui. Coba lagi dalam {remaining} detik.'}), 429
    
    file = request.files['file']
    exclude_quotes = request.form.get('exclude_quotes', 'true') == 'true'
    exclude_biblio = request.form.get('exclude_biblio', 'true') == 'true'
    exclude_abstract = True  # Hidden / always on
    exclude_small = request.form.get('exclude_small') == 'true'
    try:
        small_match_words = max(0, min(50, int(request.form.get('small_match_words', '0') or 0)))
    except (TypeError, ValueError):
        small_match_words = 0
    # Deteksi parafrasa (Semantic AI) selalu nyala; UI tak lagi menampilkan opsinya.
    # Default True agar tetap aktif walau field 'use_semantic' tidak dikirim form.
    use_semantic = request.form.get('use_semantic', 'true') == 'true'
    force_scrape = request.form.get('force_scrape') == 'true'

    if file.filename == '':
        return jsonify({'error': 'No selected file'}), 400
        
    if file and (file.filename.lower().endswith('.pdf') or file.filename.lower().endswith('.docx') or file.filename.lower().endswith('.doc')):
        filename = secure_filename(file.filename)
        # SECURITY FIX: Use cryptographically secure UUID instead of predictable timestamp
        file_id = str(uuid.uuid4())
        ext = os.path.splitext(filename)[1]

        # SECURITY FIX: Store session ID for ownership validation
        if 'session_id' not in session:
            session['session_id'] = secrets.token_urlsafe(32)

        # [AUDIT FIX 26 Sep] Cek kapasitas SEBELUM menyimpan file ke disk.
        # Versi lama: file.save() terjadi lebih dulu, sehingga saat server penuh (503)
        # file sudah tertinggal di uploads/ tanpa proses yang mengonsumsinya (orphan)
        # dan menumpuk sampai TTL cleanup 2 jam. Sekarang cek dulu -> tidak ada orphan.
        with RESULTS_DB_LOCK:
            # Cleanup inline for safety if background thread hasn't run
            cutoff = time.time() - (RESULTS_DB_TTL_HOURS * 3600)
            to_delete = [k for k, v in results_db.items() if v.get('timestamp', 0) < cutoff]
            for k in to_delete: del results_db[k]

            if len(results_db) >= MAX_RESULTS_DB_SIZE:
                return jsonify({'error': 'Server sedang sibuk memproses banyak dokumen. Coba lagi nanti.'}), 503

        filepath = os.path.join(app.config['UPLOAD_FOLDER'], f"{file_id}{ext}")
        file.save(filepath)

        # H-S4 Fix: Validate actual file magic bytes to prevent MIME type bypass
        try:
            with open(filepath, 'rb') as f_magic:
                header = f_magic.read(4)
            is_pdf = header.startswith(b'%PDF')
            is_docx = header.startswith(b'PK\x03\x04')
            is_doc = header.startswith(b'\xd0\xcf\x11\xe0')
            if not (is_pdf or is_docx or is_doc):
                os.remove(filepath)
                return jsonify({'error': 'Format file tidak valid (magic bytes mismatch). Only valid PDF or DOCX allowed.'}), 400
        except Exception:
            if os.path.exists(filepath): os.remove(filepath)
            return jsonify({'error': 'Gagal membaca berkas yang diunggah.'}), 400

        with RESULTS_DB_LOCK:
            results_db[file_id] = {
                'status': 'processing',
                'progress': 0,
                'message': 'Memulai proses...',
                'session_id': session['session_id'],  # Track ownership
                'timestamp': time.time(),
                'filename': filename,
                # Metadata untuk rescore (exclude sources) pasca-selesai.
                'filepath': filepath,
                'exclude_quotes': exclude_quotes,
                'exclude_biblio': exclude_biblio,
                'exclude_small': exclude_small,
                'use_semantic': use_semantic,
                'small_match_words': small_match_words,
            }
        thread = threading.Thread(target=process_document, args=(file_id, filepath, filename, exclude_quotes, exclude_biblio, exclude_small, use_semantic, force_scrape, exclude_abstract, small_match_words), daemon=True)
        thread.start()
        
        return jsonify({'file_id': file_id, 'filename': filename})
    return jsonify({'error': 'Hanya file PDF, DOCX, dan DOC yang diizinkan'}), 400

@app.route('/cancel/<file_id>', methods=['POST'])
def cancel_process(file_id):
    with RESULTS_DB_LOCK:
        if file_id in results_db:
            current_session = session.get('session_id')
            if results_db[file_id].get('session_id') and results_db[file_id].get('session_id') == current_session:
                results_db[file_id]['cancel_requested'] = True
                results_db[file_id]['status'] = 'cancelled'
                results_db[file_id]['message'] = 'Proses dibatalkan oleh pengguna.'
                logger.info(f"PROSES DIBATALKAN USER: {file_id}")
                return jsonify({'success': True, 'message': 'Proses berhasil dibatalkan.'})
    return jsonify({'error': 'File tidak ditemukan atau akses ditolak'}), 400

@app.route('/status/<file_id>')
def status(file_id):
    # SECURITY FIX: Validate ownership before returning status
    with RESULTS_DB_LOCK:
        if file_id not in results_db:
            return jsonify({'status': 'not_found'}), 404
        
        file_data = results_db[file_id]
        current_session = session.get('session_id')
        
        # Check ownership (fail-closed: session_id kosong juga ditolak,
        # sama seperti /report dan /download)
        if not file_data.get('session_id') or file_data.get('session_id') != current_session:
            return jsonify({'error': 'Unauthorized access'}), 403
        
        # Don't expose session_id to client
        safe_data = {k: v for k, v in file_data.items() if k != 'session_id'}
        return jsonify(safe_data)

@app.route('/report/<file_id>')
def report(file_id):
    file_data = None
    with RESULTS_DB_LOCK:
        if file_id in results_db:
            file_data = results_db[file_id]
            
    # Fallback ke Supabase / cache disk JSON jika memory terhapus atau server direstart
    if not file_data or file_data.get('status') != 'completed':
        supa_job = get_job_status_supabase(file_id)
        if supa_job and supa_job.get('status') == 'completed' and supa_job.get('result_json'):
            file_data = {
                'status': 'completed',
                'data': supa_job.get('result_json'),
                'session_id': supa_job.get('session_id')
            }
        else:
            result_json_path = os.path.join(app.config['REPORT_FOLDER'], f"{file_id}_result.json")
            if os.path.exists(result_json_path):
                try:
                    with open(result_json_path, "r", encoding="utf-8") as f:
                        disk_cache = json.load(f)
                        file_data = {
                            'status': 'completed',
                            'data': disk_cache.get('data'),
                            'session_id': disk_cache.get('session_id')
                        }
                except Exception:
                    pass
                
    if not file_data:
        return "Laporan tidak ditemukan atau telah kedaluwarsa. Silakan unggah ulang dokumen Anda.", 404
        
    current_session = session.get('session_id')

    # Ownership check yang ketat (Strict Authorization) — FAIL-CLOSED.
    # PERBAIKAN AUDIT 26 Sep: versi lama hanya menolak bila session_id ADA dan berbeda.
    # Bila session_id kosong/None (mis. data fallback dari Supabase/disk tanpa sesi),
    # kondisi pertama False -> seluruh blok 403 DILEWATI -> laporan orang lain terbuka.
    # Sekarang: session_id kosong ATAU tidak cocok -> TOLAK (fail-closed).
    if not file_data.get('session_id') or file_data.get('session_id') != current_session:
        error_html = """
        <div style="font-family: sans-serif; max-width: 600px; margin: 100px auto; padding: 30px; border-radius: 10px; background: #fee2e2; border: 1px solid #ef4444; text-align: center;">
            <h2 style="color: #b91c1c; margin-top: 0;">AKSES DITOLAK</h2>
            <p style="color: #7f1d1d; font-size: 15px;">URL laporan ini bersifat privat dan dikunci ke sesi browser pengguna lain. Anda tidak memiliki izin untuk membukanya.</p>
        </div>
        """
        return error_html, 403
    
    if file_data.get('status') == 'completed' and 'data' in file_data:
        data = file_data['data']
        
        # Dedup per-DOMAIN untuk tampilan web (sama dengan PDF report)
        seen_domains = set()
        unique_sources = []
        for source in data.get('sources', []):
            domain = source['url'].split('//')[-1].split('/')[0] if '//' in source['url'] else source['url']
            if domain in seen_domains:
                continue
            seen_domains.add(domain)
            unique_sources.append(source)
            
        data_for_html = {k:v for k,v in data.items() if k not in ('plagiarized_sentences', 'sources', 'hidden_spans')}
        data_for_html['sources'] = unique_sources

        # Match overview: nomor badge mengikuti daftar sumber ter-dedup di
        # halaman ini (URL lain dalam domain sama menunjuk badge domainnya).
        _url_to_badge = {_s.get('url', ''): _i + 1 for _i, _s in enumerate(unique_sources)}
        _domain_to_badge = {}
        for _i, _s in enumerate(unique_sources):
            _u = _s.get('url', '')
            _d = _u.split('//')[-1].split('/')[0] if '//' in _u else _u
            _domain_to_badge.setdefault(_d, _i + 1)
        _phrases = []
        for _p in data.get('plagiarized_sentences', []):
            _mu = _p.get('matched_source') or ''
            _badge = _url_to_badge.get(_mu, 0)
            if not _badge and _mu:
                _d = _mu.split('//')[-1].split('/')[0] if '//' in _mu else _mu
                _badge = _domain_to_badge.get(_d, 0)
            _phrases.append({
                'text': _p.get('text', ''),
                'badge': _badge,
                'method': _p.get('detection_method', 'ngram'),
                'source_domain': (_mu.split('//')[-1].split('/')[0] if '//' in _mu else _mu),
            })
        data_for_html['phrases'] = _phrases

        # Document viewer: teks dokumen dengan frasa terdeteksi ditandai.
        # Semua teks di-escape HTML dulu; satu-satunya markup adalah <mark>.
        if data.get('doc_text'):
            import html as _html

            _highlighted = _html.escape(data['doc_text'])
            _phrase_to_badge = {}
            for _ph in _phrases:
                _phrase_to_badge.setdefault(_ph['text'], _ph['badge'])
            for _txt in sorted(_phrase_to_badge.keys(), key=len, reverse=True):
                _frag = _html.escape(_txt)
                if _frag and _frag in _highlighted:
                    _highlighted = _highlighted.replace(
                        _frag,
                        f'<mark class="docmark" data-badge="{_phrase_to_badge[_txt]}">{_frag}</mark>',
                        1,
                    )
            data_for_html['doc_highlighted'] = _highlighted

        return render_template('report.html', data=data_for_html, file_id=file_id)
    return "Laporan belum siap atau terjadi kesalahan.", 404

@app.route('/rescore/<file_id>', methods=['POST'])
def rescore(file_id):
    """Hitung ulang skor tanpa sumber terpilih (exclude sources ala Turnitin).

    Deterministik dari korpus beku dokumen yang sama; tanpa scraping ulang.
    """
    current_session = session.get('session_id')
    with RESULTS_DB_LOCK:
        entry = dict(results_db.get(file_id) or {})
    if not entry.get('session_id') or entry.get('session_id') != current_session:
        return jsonify({'error': 'File tidak ditemukan atau akses ditolak'}), 403
    if entry.get('status') != 'completed' or not entry.get('filepath'):
        return jsonify({'error': 'Hasil belum siap untuk dihitung ulang.'}), 409
    try:
        excluded = set(json.loads(request.form.get('exclude_sources', '[]')))
    except Exception:
        return jsonify({'error': 'Format exclude_sources tidak valid.'}), 400
    if not all(isinstance(u, str) for u in excluded):
        return jsonify({'error': 'Format exclude_sources tidak valid.'}), 400

    filepath = entry['filepath']
    filename = entry.get('filename', '')
    doc_text, _warns, raw_text, hidden_spans = extract_text_auto(
        filepath,
        exclude_quotes=entry.get('exclude_quotes', True),
        exclude_biblio=entry.get('exclude_biblio', True),
        return_hidden=True,
        exclude_abstract=True,
    )
    doc_hash = hashlib.md5(doc_text.encode("utf-8")).hexdigest()[:16]
    frozen_path = get_frozen_path(filename, doc_hash)
    if not os.path.exists(frozen_path):
        return jsonify({'error': 'Korpus beku dokumen tidak ditemukan; hitung ulang tidak tersedia.'}), 409
    with open(frozen_path, encoding="utf-8") as f:
        corpus = json.load(f)
    for u in excluded:
        corpus.pop(u, None)

    calc = SimilarityCalculator(doc_text, corpus, current_filename=filename, current_hash=doc_hash)
    calc.set_exclude_small(entry.get('exclude_small', False))
    calc.set_small_match_words(entry.get('small_match_words', 0))
    calc.set_semantic(entry.get('use_semantic', True), threshold="auto", max_sources=_SEMANTIC_MAX_SOURCES)
    sorted_sources, total_similarity, plagiarized_sentences = calc.calculate()

    data = entry.get('data') or {}
    data.update({
        'total_similarity': round(total_similarity),
        'ngram_similarity': round(getattr(calc, 'ngram_similarity', total_similarity), 2),
        'semantic_similarity': round(getattr(calc, 'semantic_similarity', 0.0), 2),
        'raw_similarity': round(getattr(calc, 'raw_similarity', total_similarity), 2),
        'sources': sorted_sources,
        'plagiarized_sentences': plagiarized_sentences,
        'section_scores': getattr(calc, 'section_scores', []),
        'self_excluded_sources': getattr(calc, 'excluded_self_sources', []),
        'excluded_sources_count': len(excluded),
        'hidden_spans': hidden_spans if hidden_spans else [],
    })
    if raw_text and raw_text.strip() != doc_text.strip():
        try:
            _, _fooled_sim, _ = calculate_similarity(
                raw_text, corpus, entry.get('exclude_small', False),
                use_semantic=entry.get('use_semantic', True),
                semantic_threshold="auto", semantic_max_sources=10,
                small_match_words=entry.get('small_match_words', 0))
            data['fooled_similarity'] = round(_fooled_sim)
        except Exception as fooled_e:
            logger.warning(f"Rescore: skor kedua gagal: {fooled_e}")

    matched_snippets = []
    for ps in (plagiarized_sentences or [])[:10]:
        if ps.get('matched_text'):
            matched_snippets.append({
                'document_text': ps.get('text', '')[:400],
                'source_text': ps.get('matched_text', '')[:400],
                'similarity': round(ps.get('similarity_score', 0) * 100, 1) if ps.get('similarity_score') else None,
                'source_url': ps.get('matched_source', ''),
                'method': ps.get('detection_method', 'ngram'),
            })
    data['matched_snippets'] = matched_snippets

    with RESULTS_DB_LOCK:
        if file_id in results_db:
            results_db[file_id]['data'] = data

    report_pdf_path = os.path.join(app.config['REPORT_FOLDER'], f"{file_id}_report.pdf")
    try:
        generate_report_pdf(filepath, report_pdf_path, data)
        data.pop('pdf_error', None)
    except Exception as pdf_e:
        logger.warning(f"Rescore: gagal membuat ulang PDF: {pdf_e}")
        data['pdf_error'] = str(pdf_e)[:200]
    try:
        result_json_path = os.path.join(app.config['REPORT_FOLDER'], f"{file_id}_result.json")
        with open(result_json_path, "w", encoding="utf-8") as f:
            json.dump({'status': 'completed', 'data': data, 'session_id': entry.get('session_id')}, f, ensure_ascii=False)
    except Exception as e:
        logger.info(f"Rescore: gagal simpan cache JSON: {e}")
    save_job_status_supabase(file_id, entry.get('session_id', ''), 'completed', 100, 'Selesai (hitung ulang).', data)
    return jsonify({'success': True, 'total_similarity': data['total_similarity'], 'excluded': len(excluded)})


@app.route('/download/<file_id>')
def download_report(file_id):
    current_session = session.get('session_id')
    file_data = None
    
    with RESULTS_DB_LOCK:
        if file_id in results_db:
            file_data = results_db[file_id]
            
    # Fallback ke cache disk JSON jika memory terhapus
    if not file_data:
        result_json_path = os.path.join(app.config['REPORT_FOLDER'], f"{file_id}_result.json")
        if os.path.exists(result_json_path):
            try:
                with open(result_json_path, "r", encoding="utf-8") as f:
                    disk_cache = json.load(f)
                    file_data = {
                        'session_id': disk_cache.get('session_id'),
                        'data': disk_cache.get('data')
                    }
            except Exception:
                pass

    # Ownership check yang ketat (Strict Authorization) — FAIL-CLOSED (perbaikan audit 26 Sep).
    # Sama seperti /report: session_id kosong kini DITOLAK, bukan dibiarkan lolos.
    if not file_data or not file_data.get('session_id') or file_data.get('session_id') != current_session:
        error_html = """
        <div style="font-family: sans-serif; max-width: 600px; margin: 100px auto; padding: 30px; border-radius: 10px; background: #fee2e2; border: 1px solid #ef4444; text-align: center;">
            <h2 style="color: #b91c1c; margin-top: 0;">AKSES DITOLAK</h2>
            <p style="color: #7f1d1d; font-size: 15px;">PDF ini bersifat privat dan dikunci ke sesi browser pengguna lain. Anda tidak memiliki izin untuk mengunduhnya.</p>
        </div>
        """
        return error_html, 403

    report_pdf_path = os.path.join(app.config['REPORT_FOLDER'], f"{file_id}_report.pdf")
    if os.path.exists(report_pdf_path):
        filename = file_id
        if file_data and 'data' in file_data:
            filename = file_data['data'].get('filename', file_id)

        download_name = f"{filename}_report.pdf"
        return send_file(report_pdf_path, as_attachment=True, download_name=download_name)
    return "PDF Report tidak ditemukan.", 404

if __name__ == '__main__':
    import socket
    import signal
    
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        local_ip = s.getsockname()[0]
        s.close()
    except:
        local_ip = "127.0.0.1"
    
    def on_ctrl_c(sig, frame):
        print("\n[!] Mematikan server dan ngrok...")
        try:
            from pyngrok import ngrok
            ngrok.kill()
        except:
            pass
        
        # Eksekusi pemusnahan diri paksa dari tingkat OS untuk menghindari Ghost Process
        subprocess.run(["taskkill", "/F", "/IM", "ngrok.exe"], capture_output=True, shell=True)
        subprocess.run(["taskkill", "/F", "/PID", str(os.getpid())], capture_output=True, shell=True)
        os._exit(0)
    

    signal.signal(signal.SIGINT, on_ctrl_c)
    
    print("\n==================================================")
    logger.info(f"Akses Lokal (IP)   : http://{local_ip}:5001")
    
    # Jalankan Ngrok di thread terpisah agar crash-nya tidak mematikan Flask
    # SEC-03: Ngrok kini opsional via environment variable
    if os.environ.get('USE_NGROK', 'false').lower() == 'true':
        def start_ngrok():
            try:
                from pyngrok import ngrok
                import logging
                # Sembunyikan pesan warning ngrok agar tidak memenuhi terminal
                logging.getLogger("pyngrok").setLevel(logging.CRITICAL)
                ngrok.kill()
                public_url = ngrok.connect(5001)
                logger.info(f"Akses Publik Ngrok : {public_url.public_url}")
            except Exception as e:
                logger.info(f"Ngrok tidak tersedia: {e}")
        
        ngrok_thread = threading.Thread(target=start_ngrok, daemon=True)
        ngrok_thread.start()
    else:
        logger.info(f"Akses Publik Ngrok : DINONAKTIFKAN (Gunakan USE_NGROK=true untuk mengaktifkan)")
        
    print("==================================================\n")
    
    # SEC-02: Matikan debug=True untuk mencegah remote code execution via Werkzeug
    app.run(host='0.0.0.0', port=5001, debug=False, use_reloader=False)

