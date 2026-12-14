# OpenPlagiarismChecker

[![CI](https://github.com/Raflyf/OpenPlagiarismChecker/actions/workflows/tests.yml/badge.svg)](https://github.com/Raflyf/OpenPlagiarismChecker/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

OpenPlagiarismChecker is a self-hosted plagiarism checker for academic documents, with a focus on Indonesian sources. Upload a PDF or DOCX file and the system extracts its text, searches public academic sources for candidate matches, downloads the matching sources, and scores the document with exact n-gram matching and multilingual semantic similarity. Everything runs locally.

> This is an independent research project. It is not a replacement for an institutional plagiarism detection service, and a similarity score is not a plagiarism verdict.

## Features

- Exact matching with 5-word shingles, union of matched words, and conservative gap filling.
- Paraphrase detection with the `paraphrase-multilingual-MiniLM-L12-v2` sentence embedding model.
- Quote and bibliography exclusion. Cited quotes are excluded; uncited quotes are still counted.
- Hidden text detection for small-font and hidden spans, with a second score that shows what a checker that misses hidden text would report.
- Per-section scores, matched text snippets, and a highlighted PDF report.
- Internal student paper repository, plus self-exclusion so resubmissions of the same document do not match themselves.
- Report page match overview with per-phrase source links, exclude-sources rescoring from the frozen corpus, and an optional small-match filter (ignore matches under 8 words).
- Concurrent retrieval from international indexes, Indonesian academic portals, university thesis repositories, and general web search.

## How scoring works

1. **Extraction.** Text is extracted from PDF or DOCX, including hidden-text analysis, then cleaned (front matter, bibliography, and cited quotes removed by default).
2. **Exact matching (Layer 1).** The document and each source are split into 5-word shingles. Matched words are unioned so overlapping matches are not counted twice.
3. **Semantic matching (Layer 2).** Sentences with low exact overlap are embedded and compared against source sentences. The threshold adapts to the exact score:

   ```text
   semantic_threshold = 0.79 + 0.025 * sqrt(ngram_similarity)
   ```

4. **Character fuzzy annotation (Layer 3)** and **cross-language matching (Layer 4)** add transparency signals without changing the score.

The final score is the measured overlap. No offset is subtracted from the result; calibration is applied to the semantic threshold parameter only. See [docs/evaluation.md](docs/evaluation.md) for methodology, benchmark data, and limitations.

## Quick start

Requirements: Python 3.11. A GPU is used for semantic matching when available and is optional. The embedding model (about 470 MB) is downloaded on first use.

**Windows:** double-click `run.bat`.
**Linux or macOS:** run `./run.sh`.

Both install dependencies into `.venv`, create `.env` from `.env.example` on first run, and open http://localhost:5001.

Manual setup:

```bash
git clone https://github.com/Raflyf/OpenPlagiarismChecker.git
cd OpenPlagiarismChecker
python -m venv .venv
# Windows: .venv\Scripts\activate
# Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
cd app && python server.py
```

Fill in the API keys you need in `.env` (repository root). All keys are optional; providers without keys are skipped or rate limited. Scanned PDFs require a Tesseract installation for OCR; without it the system shows an explicit warning instead of a zero score.

## Configuration

Every variable used by the code is documented in [.env.example](.env.example). The main ones:

| Variable | Purpose |
|---|---|
| `SUPABASE_URL`, `SUPABASE_KEY` | Optional cloud sync for the corpus bank and job status |
| `GOOGLE_API_KEYS`, `GOOGLE_CX_ID` | Google Custom Search (legacy projects only) |
| `S2_API_KEY`, `SERPAPI_KEY` | Semantic Scholar and Google Scholar providers |
| `COHERE_KEY` | Query expansion and cross-language translation |
| `ABSTRACT_KEY` | Proxy fetch for repositories that block direct requests |
| `USE_NGROK` | Expose the local server through ngrok |

## Sources

Retrieval runs concurrently across:

- **International:** OpenAlex, Crossref, Semantic Scholar, DOAJ, BASE, CORE, Europe PMC, PubMed, arXiv, and Google Scholar via SerpAPI.
- **Indonesian:** GARUDA, Indonesia OneSearch, Neliti, and MORAREF.
- **University repositories:** selected Indonesian e-thesis repositories (EPrints, DSpace, and OJS based).
- **General web:** DuckDuckGo and Google search, with a reader fallback for JavaScript-heavy pages.

## Project layout

```text
OpenPlagiarismChecker/
├── app/
│   ├── engine/        # extractor, shingling, semantic similarity, web retrieval, PDF report, storage clients
│   ├── templates/     # Web interface (index and report pages)
│   ├── static/        # Static assets
│   ├── server.py      # Flask application
│   └── run_test_groundtruth.py
├── docs/
│   └── evaluation.md  # Methodology, benchmark results, limitations
├── tests/             # Regression tests (pytest -q)
├── requirements.txt
├── run.bat            # Windows launcher
└── run.sh             # Unix launcher
```

## Validation

The regression suite covers the pure scoring and extraction functions (quote classification, bibliography exclusion, self-exclusion, attribution, redirect safety, and threshold behavior). Install test dependencies with `pip install -r requirements-dev.txt`, then run `pytest -q`. Benchmark documents with reference scores are kept local because they contain student work; methodology and aggregate results are published in [docs/evaluation.md](docs/evaluation.md).

## Limitations

- Only public sources are searched. Paywalled and internal institutional repositories are out of reach, as they are for any public system.
- A high score means text overlap, not proven plagiarism. Interpretation stays with the reviewer.
- Benchmark calibration is based on a small set of Indonesian academic documents. Treat scores outside that domain with care.

## License

MIT. See [LICENSE](LICENSE).

Developed by Rafly Firmansyah as an independent open-source project for transparent academic similarity analysis.
