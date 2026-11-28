---
name: Tiket kerja
about: Satu tema pekerjaan dengan langkah berurutan dan acceptance criteria yang bisa diuji
title: ""
labels: []
---

- **Induk:** #N (Kelompok M<N>: ...)
- **Urutan:** M<N> langkah n dari m (lihat issue gerbang berlabel `stage-gate`)
- **Prioritas / Ukuran:** P1 / M
- **Tergantung:** #N, atau "tidak ada"
- **Terkait:** #N
- **Asal:** audit, permintaan pemilik, atau temuan
- **Komponen target:** `path:line`
- **Pola acuan:** kode atau issue yang ditiru

## Kegunaan

Dua sampai empat kalimat bahasa awam: masalahnya apa, dan apa yang berubah bagi pengguna atau operator.

## 1. Konteks

**Terbukti** (dicek YYYY-MM-DD di `develop` <sha>):

| # | Fakta | Lokasi |
|---|---|---|
| 1 | | `path:line` |

**Belum diverifikasi:** yang belum dicek; jadikan langkah di bagian 2.

**Istilah:**

- *Istilah*: arti singkat.

## 2. Rincian pekerjaan

Kerjakan berurutan dari atas. Satu langkah = satu commit, kecuali disebut lain. Branch: `m<N>/<slug>` dari `develop` terbaru.

Progres:

- [ ] 2.1 Judul langkah

### 2.1 Judul langkah

- **Siapa:** programmer atau owner
- **Kenapa:** satu kalimat
- **Berkas:** `path:line`
- **Lakukan:**
  1. Perintah atau perubahan persis.
- **Cek:** perintah dan hasil yang diharapkan
- **Bila gagal:** apa yang dicek
- **Commit:** `type(scope): description`

## 3. Acceptance criteria

- [ ] Kriteria yang bisa diuji.

## 4. Catatan

**Cara menguji:**

```bash
make check
```

**Batasan dan risiko:**

**Aturan kode:** satu commit per langkah, Conventional Commits, tanpa nomor tiket di komentar kode.

## 5. Keputusan terbuka

Hapus bagian ini bila tidak ada keputusan. **K1. Pertanyaan.** (a) ... (b) ... Rekomendasi: ... Beri label `needs-decision`.
