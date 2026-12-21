# NOTICE — Copyright & Legal Licenses

Public domain and licensed status of the texts, attribution of sources and fonts, third-party licenses.

## 1. Book Content Copyright & Licensing Status

Manuscripts curated, ingested, and presented in Project Baca are either legally in the **Public Domain** or distributed free to readers under an **open license or rights-holder license agreement**:

1. **Indonesian Law (Law No. 28/2014 on Copyright):**
   - Under Article 58(1), copyright on written works lasts for the life of the author plus 70 years after their death, calculated from January 1 of the following year.
   - After this period, works enter the public domain and may be read, reproduced, and adapted freely without royalty obligations.
2. **Berne Convention & International Terms:**
   - Public-domain classic literature included has passed the term of copyright protection under international rule of the shorter term.
3. **Openly Licensed & Rights-Holder Licensed Works:**
   - Openly licensed works (such as CC0 or CC BY-NC) and works licensed from publishers or rights holders are distributed free to readers under their respective license terms, recorded per title in the catalog.

## 2. Manuscript & Typography Attribution

Raw texts and typography are sourced from open literary preservation initiatives:

* **Project Gutenberg:** [www.gutenberg.org](https://www.gutenberg.org) — Public domain text archive.
* **Standard Ebooks:** [standardebooks.org](https://standardebooks.org) — Clean typography and modern EPUB3 editions.
* **Typography:** Fonts (*EB Garamond*, *Newsreader*, *Plus Jakarta Sans*) licensed under [SIL Open Font License 1.1](http://scripts.sil.org/OFL), self-hosted from `crates/web/fonts/` (woff2 subsets from Google Fonts) with each family's `OFL-*.txt` alongside.

## 3. Third-Party Open Source Software

* **Rust Ecosystem:** Axum (MIT), Leptos (MIT/Apache-2.0), SeaORM (MIT/Apache-2.0), Tokio (MIT), lettre (MIT), utoipa (MIT/Apache-2.0).
* **Database & Infrastructure:** PostgreSQL (PostgreSQL License), pgvector (PostgreSQL License), Valkey (BSD-3-Clause), MinIO (AGPLv3), Mailpit (MIT).
* **Common password list:** SecLists `10k-most-common.txt` (MIT, Daniel Miessler), entries of 8 characters or more in `crates/shared/src/common_passwords.txt`.
* **AI & Embeddings:** text-embeddings-inference 1.9 (Apache-2.0, Hugging Face) with ONNX Runtime (MIT), serving EmbeddingGemma 300M (Google DeepMind) as the 4-bit ONNX export by onnx-community at a pinned revision. Gemma is provided under and subject to the Gemma Terms of Use found at ai.google.dev/gemma/terms, including the Gemma Prohibited Use Policy (ai.google.dev/gemma/prohibited_use_policy); the `anthropic` Python SDK 2.12.0 (Apache-2.0).
## 4. Project License

The Project Baca source code is proprietary, all rights reserved; see [LICENSE](LICENSE). Versions 0.1.1 and earlier were released under MIT OR Apache-2.0 and stay under those terms for whoever obtained them. Book texts stay under their own status (public domain, open license, or rights-holder license) and fonts under the SIL Open Font License 1.1 regardless of the code license.

## 5. Disclaimer of Warranty

Project Baca software is provided "AS IS", without warranties of any kind, express or implied, including fitness for a particular purpose or merchantability.
