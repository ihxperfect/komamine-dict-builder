# KomaMine Offline Dictionary Builder (`komamine-dict-builder`)

Reproducible offline dictionary sanitization, compilation, and verification scripts for **KomaMine**, published openly in compliance with **Creative Commons Attribution-ShareAlike 4.0 International (CC BY-SA 4.0)** obligations.

> **KomaMine Legal & Privacy Pages:** <https://ihxperfect.github.io/komamine-legal/>

---

## 1. Purpose & Legal Sanitization

`build_dict.py` compiles compliant open-source Japanese linguistic datasets into a single read-only SQLite 3 database (`dict.sqlite`) compressed with LZMA (`.xz`) for on-device extraction on iOS.

Strict compliance & sanitization rules enforced during compilation:
- **JMdict_e (EDRDG, CC BY-SA 4.0):** Retains **English-only** glosses (`xml:lang="eng"` or default). All non-English glosses are stripped.
- **KANJIDIC2 (EDRDG, CC BY-SA 4.0):** Explicitly strips all third-party proprietary lookup codes (`<dic_number>`, `<query_code>` such as SKIP, Four Corner, Morohashi, Spahn/Hadamitzky, De Roo) and non-Japanese readings (`pinyin`, `korean_r`, `korean_h`, `vietnam`).
- **JmdictFurigana (Data: CC BY-SA 4.0 / Code: MIT):** Exact character-by-character kanji-to-kana ruby alignment.
- **NINJAL UniDic 2.1.2 kana-accent (3-Clause BSD):** Extracts standard Japanese pitch accent nuclei (`aType`) from dictionary base forms (`cForm` in `*` / `終止形-一般`).
- **Jiten.moe Global Frequency (CC BY-SA 4.0):** Media vocabulary frequency rankings with strict kana-preferred isolation so rare kanji homographs never hijack high-frequency kana entries.
- **Jonathan Waller JLPT Lists (CC BY):** Community-estimated JLPT N5–N1 tags (not official JEES / Japan Foundation test lists).
- **Excluded Datasets:** Wadoku (NC), JPDB, NINJAL BCCWJ, Innocent Corpus, and Kanjium are **never** included.

---

## 2. Reproducing `dict.sqlite.xz`

### Full Build (from raw upstream sources)

```bash
python3 build_dict.py \
  --jmdict JMdict_e.xml \
  --kanjidic kanjidic2.xml \
  --furigana JmdictFurigana.json \
  --freq jiten_freq.csv \
  --jlpt jlpt_vocab.zip \
  --pitch unidic-mecab_kana-accent-2.1.2_src.zip \
  --output build/dict.sqlite
```

This produces `build/dict.sqlite` and `build/dict.sqlite.xz`. The built-in quality gate automatically aborts with a non-zero exit code if pitch accents or JLPT levels are missing.

### Incremental Annotation Enrichment

```bash
python3 build_dict.py \
  --enrich-existing dict.sqlite.xz \
  --freq jiten_freq.csv \
  --jlpt jlpt_vocab.zip \
  --pitch unidic-mecab_kana-accent-2.1.2_src.zip \
  --output build/dict.sqlite
```

### Automated Quality & Regression Verification

```bash
python3 verify_dict.py build/dict.sqlite.xz
```

`verify_dict.py` verifies minimum coverage thresholds, N5–N1 distribution, zero FTS5 virtual tables, zero unauthorized/mis-injected glosses, sample entry pitch/JLPT accuracy, and homophone ranking isolation (`いい`, `よい`, `する`, `くれる`).

### Upstream Source Links

| Dataset | Source URL | License |
| :--- | :--- | :--- |
| JMdict_e | <http://ftp.edrdg.org/pub/Nihongo/JMdict_e.gz> | CC BY-SA 4.0 |
| KANJIDIC2 | <http://ftp.edrdg.org/pub/Nihongo/kanjidic2.xml.gz> | CC BY-SA 4.0 |
| JmdictFurigana | <https://github.com/Doublevil/JmdictFurigana/releases/latest> | Data CC BY-SA 4.0 / Code MIT |
| NINJAL UniDic 2.1.2 kana-accent | <https://clrd.ninjal.ac.jp/unidic_archive/cwj/2.1.2/unidic-mecab_kana-accent-2.1.2_src.zip> | 3-Clause BSD (GPL/LGPL/BSD tri-license) |
| Jiten.moe Frequency | <https://api.jiten.moe/api/frequency-list/download?downloadType=csv> | CC BY-SA 4.0 |
| Jonathan Waller JLPT | <https://www.tanos.co.uk/jlpt/> (CSV via <https://github.com/Bluskyo/JLPT_Vocabulary>) | CC BY (CSV wrapper MIT) |

---

## 3. Licensing

- **Scripts (`build_dict.py`, `verify_dict.py`, `check_dict_updates.py`):** MIT License — see [LICENSE](LICENSE).
- **Compiled Dictionary Derivatives (`dict.sqlite` / `dict.sqlite.xz`):** Distributed under **CC BY-SA 4.0** (incorporating UniDic 2.1.2 under 3-Clause BSD and Jonathan Waller JLPT under CC BY) — see [DATA_LICENSES.md](DATA_LICENSES.md).
