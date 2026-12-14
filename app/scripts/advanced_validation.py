import os, sys, json, re, glob
os.environ["PYTHONIOENCODING"] = "utf-8"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from engine.extractor import extract_text_auto
import engine.shingling as shingling
from engine.shingling import calculate_similarity
import engine.semantic_similarity as sem_sim

# Caching for model.encode to speed up 55x iterations
_encode_cache = {}
original_get_model = sem_sim.get_model

class CachedModel:
    def __init__(self, real_model):
        self.real_model = real_model
        
    def encode(self, sentences, **kwargs):
        if isinstance(sentences, str):
            return self.real_model.encode(sentences, **kwargs)
        
        # Kunci cache wajib menyertakan kwargs (convert_to_tensor/batch_size/
        # device): kunci lama hanya tuple kalimat sehingga tensor hasil
        # model/device lain bisa tersaji untuk panggilan yang berbeda.
        key = hash((tuple(sentences), tuple(sorted((k, repr(v)) for k, v in kwargs.items()))))
        if key in _encode_cache:
            return _encode_cache[key]

        res = self.real_model.encode(sentences, **kwargs)
        if len(_encode_cache) > 2000:
            _encode_cache.clear()
        _encode_cache[key] = res
        return res
        
def cached_get_model(*args, **kwargs):
    model = original_get_model(*args, **kwargs)
    return CachedModel(model)
    
sem_sim.get_model = cached_get_model

BASE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "test_documents")
FROZEN = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "frozen_corpus")
os.makedirs(FROZEN, exist_ok=True)

import hashlib

def get_frozen_path(original_filename, doc_hash):
    matches = glob.glob(os.path.join(FROZEN, f"*{doc_hash}.json"))
    if matches:
        return matches[0]
    safe_name = re.sub(r'[^\w\-]', '_', os.path.splitext(original_filename)[0])
    safe_name = re.sub(r'_+', '_', safe_name).strip('_')[:35]
    if not safe_name:
        safe_name = "doc"
    return os.path.join(FROZEN, f"web_{safe_name}_{doc_hash}.json")

def get_2026_dataset():
    """Mengambil 8 dokumen Lulusan 2026 (mengabaikan 3 dokumen 2025)."""
    exclude_2025 = ["muhammad ihsan", "tsaural", "tsaurahalwa", "tesyar"]
    docs = []
    for path in sorted(glob.glob(os.path.join(BASE, "**", "*"), recursive=True)):
        if not path.lower().endswith((".pdf", ".docx", ".txt")):
            continue
        fname = os.path.basename(path)
        
        # Skip 2025 grads
        lower_name = fname.lower()
        if any(exc in lower_name for exc in exclude_2025):
            continue
            
        m = re.search(r'(\d+)\s*%', fname)
        target = int(m.group(1)) if m else None
        if target is None: continue
        
        slug = re.sub(r'\s*\d+\s*%', '', os.path.splitext(fname)[0]).strip()
        slug = re.sub(r'[^\w]+', '_', slug).strip('_')[:40]
        
        # Get frozen corpus
        doc_text, warns = extract_text_auto(path, exclude_quotes=True, exclude_biblio=True)
        doc_hash = hashlib.md5(doc_text.encode("utf-8")).hexdigest()[:16]
        frozen_path = get_frozen_path(fname, doc_hash)
        
        corpus = {}
        if os.path.exists(frozen_path):
            try:
                with open(frozen_path, "r", encoding="utf-8") as f:
                    corpus = json.load(f)
            except Exception:
                pass
                
        if not corpus:
            print(f"Peringatan: {fname} tidak memiliki frozen corpus. Run groundtruth script dulu.")

        # Fingerprint isi (teks dokumen + korpus) — kunci cache MAE lama hanya
        # slug+parameter sehingga perubahan korpus/teks memakai skor basi.
        _fp_hash = hashlib.sha256()
        for _u in sorted(corpus.keys()):
            _fp_hash.update(_u.encode("utf-8"))
            _fp_hash.update(hashlib.sha256(corpus[_u].encode("utf-8", errors="ignore")).digest())
        _fp = hashlib.sha256((doc_hash + "|" + _fp_hash.hexdigest()).encode("utf-8")).hexdigest()[:16]

        docs.append({
            'name': slug,
            'target': target,
            'text': doc_text,
            'corpus': corpus,
            'text_hash': doc_hash,
            'fp': _fp,
        })
    return docs

import json
import os

CACHE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sim_cache.json")

try:
    with open(CACHE_FILE, "r") as f:
        _sim_cache = json.load(f)
except Exception:
    _sim_cache = {}

def evaluate_mae(docs, base, multiplier):
    """Menghitung MAE untuk kombinasi parameter (konstanta modul dipulihkan
    via finally, termasuk saat evaluasi gagal di tengah jalan)."""
    _orig = (shingling.SEMANTIC_THRESH_BASE, shingling.SEMANTIC_THRESH_MULTIPLIER)
    shingling.SEMANTIC_THRESH_BASE = base
    shingling.SEMANTIC_THRESH_MULTIPLIER = multiplier
    try:
        errors = []
        for i, doc in enumerate(docs):
            if not doc['corpus']: continue

            cache_key = f"{doc['name']}_{doc.get('text_hash', '?')}_{doc.get('fp', '?')}_{base:.4f}_{multiplier:.4f}"
            if cache_key in _sim_cache:
                total_sim = _sim_cache[cache_key]
            else:
                print(f"  [+] Mengevaluasi doc {i+1}/{len(docs)}: {doc['name']}...", flush=True)
                sources, total_sim, phrases = calculate_similarity(
                    doc['text'], doc['corpus'], exclude_small=True, use_semantic=True,
                    semantic_threshold="auto")
                _sim_cache[cache_key] = total_sim

                # Auto-save ke disk
                with open(CACHE_FILE, "w") as f:
                    json.dump(_sim_cache, f)

            errors.append(abs(round(total_sim) - doc['target']))

        return sum(errors) / len(errors) if errors else 999.0
    finally:
        shingling.SEMANTIC_THRESH_BASE, shingling.SEMANTIC_THRESH_MULTIPLIER = _orig

def sensitivity_analysis(docs):
    print("Mulai Threshold Sensitivity Analysis...", flush=True)
    bases = [0.75, 0.76, 0.77, 0.78, 0.79, 0.80, 0.81, 0.82, 0.83, 0.84, 0.85]
    multipliers = [0.010, 0.015, 0.020, 0.025, 0.030]
    
    results = []
    best_mae = 999
    best_params = None
    
    for b in bases:
        for m in multipliers:
            print(f"[*] Menguji Base {b:.2f}, Multiplier {m:.3f}...", flush=True)
            mae = evaluate_mae(docs, b, m)
            results.append((b, m, mae))
            if mae < best_mae:
                best_mae = mae
                best_params = (b, m)
                
    return results, best_params

def loocv(docs):
    print("Mulai Leave-One-Out Cross-Validation (LOOCV)...", flush=True)
    bases = [0.75, 0.76, 0.77, 0.78, 0.79, 0.80, 0.81, 0.82, 0.83, 0.84, 0.85]
    multipliers = [0.010, 0.015, 0.020, 0.025, 0.030]
    
    loocv_errors = []
    loocv_details = []
    
    for i, holdout in enumerate(docs):
        train_docs = docs[:i] + docs[i+1:]
        
        # Grid search on train docs
        best_mae = 999
        best_params = (0.80, 0.02)
        for b in bases:
            for m in multipliers:
                mae = evaluate_mae(train_docs, b, m)
                if mae < best_mae:
                    best_mae = mae
                    best_params = (b, m)
                    
        # Test on holdout
        holdout_mae = evaluate_mae([holdout], best_params[0], best_params[1])
        loocv_errors.append(holdout_mae)
        loocv_details.append({
            'doc': holdout['name'],
            'best_train_params': best_params,
            'train_mae': best_mae,
            'test_error': holdout_mae
        })
        print(f"Holdout: {holdout['name']}, Best params: {best_params}, Test Error: {holdout_mae}", flush=True)
        
    avg_loocv_mae = (sum(loocv_errors) / len(loocv_errors)) if loocv_errors else 999.0
    return avg_loocv_mae, loocv_details

def main():
    docs = get_2026_dataset()
    if not docs:
        print("Tidak ada dokumen dataset 2026 ditemukan.")
        return
        
    print(f"Total dataset (Lulusan 2026): {len(docs)} dokumen")
    
    # Grid Search / Sensitivity Analysis
    results, best_params = sensitivity_analysis(docs)
    
    # LOOCV
    avg_loocv_mae, loocv_details = loocv(docs)
    
    # Default evaluate (parameter engine saat ini, dibaca hidup dari modul)
    default_mae = evaluate_mae(docs, shingling.SEMANTIC_THRESH_BASE, shingling.SEMANTIC_THRESH_MULTIPLIER)
    
    # Generate Markdown Report
    report = f"""# Laporan Analisis Validasi Tingkat Lanjut (Advanced Validation)

## 1. Threshold Sensitivity Analysis
Analisis sensitivitas mengevaluasi rentang base threshold (0.75 - 0.85) dan multiplier (0.010 - 0.030) pada **Dataset Core 2026** (8 dokumen).

- **Parameter Eksisting (engine saat ini):** Base {shingling.SEMANTIC_THRESH_BASE}, Multiplier {shingling.SEMANTIC_THRESH_MULTIPLIER}
- **MAE Parameter Eksisting:** {default_mae:.2f}%
- **Parameter Terbaik Empiris:** Base {best_params[0]}, Multiplier {best_params[1]} (MAE: {min([r[2] for r in results]):.2f}%)

### Matriks Hasil (Base x Multiplier = MAE)
| Base | Multiplier 0.010 | Multiplier 0.015 | Multiplier 0.020 | Multiplier 0.025 | Multiplier 0.030 |
|------|------------------|------------------|------------------|------------------|------------------|
"""
    
    bases = sorted(list(set([r[0] for r in results])))
    multipliers = sorted(list(set([r[1] for r in results])))
    
    for b in bases:
        row = f"| {b:.2f} |"
        for m in multipliers:
            val = next(r[2] for r in results if r[0] == b and r[1] == m)
            row += f" {val:.2f}% |"
        report += row + "\n"
        
    report += f"""
## 2. Leave-One-Out Cross-Validation (LOOCV)
LOOCV membuktikan model tidak overfitted. Setiap dokumen secara bergantian menjadi set uji, sementara 7 dokumen lainnya menjadi set latih untuk mencari parameter terbaik.

**Rata-rata MAE LOOCV (Test Error): {avg_loocv_mae:.2f}%**

*Bandingkan MAE LOOCV dengan MAE in-sample parameter engine ({default_mae:.2f}%) dan dengan holdout terburuk pada tabel — kedekatan rata-rata saja bukan bukti "kebal overfitting".*

| Dokumen Uji (Holdout) | Parameter Latih Terbaik | Error Latih (MAE) | Error Uji (MAE) |
|-----------------------|-------------------------|-------------------|-----------------|
"""

    for detail in loocv_details:
        p = detail['best_train_params']
        report += f"| {detail['doc']} | Base {p[0]:.2f}, Mult {p[1]:.3f} | {detail['train_mae']:.2f}% | **{detail['test_error']:.2f}%** |\n"
        
    _worst_holdout = max((d['test_error'] for d in loocv_details), default=999.0)
    report += f"""
## 3. Kesimpulan Validasi
1. **Sensitivitas:** sel terbaik grid adalah Base {best_params[0]} x Multiplier {best_params[1]} (MAE {min([r[2] for r in results]):.2f}%). Bandingkan dengan MAE parameter engine saat ini di §1 sebelum menyimpulkan stabilitas atau lembah optimum.
2. **Generalisasi (LOOCV):** rata-rata {avg_loocv_mae:.2f}%, tetapi holdout terburuk { _worst_holdout:.2f}%. Gunakan holdout terburuk sebagai batas kehati-hatian klaim generalisasi — rata-rata saja menyembunyikan dokumen yang gagal digeneralisasi.
"""
    
    out_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "docs", "threshold_sensitivity_analysis.md")
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(report)
        
    # Also save artifact (best-effort: path tak valid tidak boleh menggagalkan laporan utama)
    if os.environ.get('APPDATA_DIR'):
        try:
            artifact_path = os.path.join(os.environ.get('APPDATA_DIR', ''), "threshold_sensitivity_analysis.md")
            with open(artifact_path, "w", encoding="utf-8") as f:
                f.write(report)
        except Exception as artifact_e:
            print(f"Peringatan: gagal menyimpan artefak APPDATA: {artifact_e}", flush=True)
            
    print(f"\nLaporan disimpan ke {out_path}")

if __name__ == "__main__":
    main()
