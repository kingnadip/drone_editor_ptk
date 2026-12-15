# AI Studio — Arsitektur, Workflow, dan Rekomendasi Training

## 1. Tujuan desain

AI Studio bukan tempat untuk langsung mengganti model produksi. AI Studio adalah ruang eksperimen terkontrol untuk mengumpulkan referensi, memberi anotasi, membuat snapshot dataset, melatih kandidat, menguji pada video sumber yang terpisah, membandingkan dengan baseline, lalu mempromosikan model hanya setelah hasilnya lolos evaluasi.

Prinsip utama: akurasi, presisi, kualitas temporal, dan keselamatan produksi lebih penting daripada jumlah model atau kecepatan training.

## 2. Komponen yang tersedia

- **Reference import**: mengimpor video/URL referensi, mengekstrak frame, menormalisasi nama lokasi/tanggal/jam, menyimpan status review dan fingerprint untuk mengurangi duplikasi.
- **Annotation workspace**: anotasi bounding box, auto-label sebagai usulan awal, koreksi manual, status approval, dan versi dataset.
- **Drone detector evaluation lab**: evaluasi detector terhadap split sumber-video yang deterministik; split 70/15/15 berbasis kelompok video/sesi, bukan frame acak, untuk menghindari kebocoran frame dari video yang sama ke train dan test.
- **YOLOX training**: fine-tuning kandidat YOLOX, independent test-metric gates, dan aktivasi otomatis hanya bila baseline held-out tersedia serta regresi berstatus `passed`. Aktivasi manual juga tidak dapat melewati baseline gate.
- **RT-DETRv4 training**: fine-tuning kandidat RT-DETRv4 dengan validasi dan pemeriksaan output; kandidat tidak diaktifkan otomatis.
- **Shot-quality temporal training**: CNN-GRU untuk sinyal kualitas lintas-frame; training menunggu slot eksklusif dan headroom agar tidak mengganggu produksi. Status `completed_review_only` tetap memerlukan review; `auto_cut_ready` menandakan model memenuhi gate kualitas temporal.
- **Model/runtime registry**: kandidat, konfigurasi, baseline evaluasi, dan metadata model dipisahkan dari model produksi yang aktif.

## 2.1 Model, library, dan framework

- **Deteksi objek utama**: RT-DETRv4-S sebagai jalur detector utama; YOLOX-S sebagai fallback/kandidat yang dapat dilatih. AI Manager option 1/core dan option 7/all_safe kini mengunduh checkpoint RT-DETRv4-S secara standalone, memverifikasi SHA-256, memeriksa graph ONNX, dan menjalankan forward self-test pada ONNX Runtime CPU. OpenCV menangani frame decode/transformasi, sedangkan OpenVINO menyediakan jalur inference lokal yang sesuai.
- **Temporal vision**: MobileNetV3 dan S3D checkpoint menyediakan representasi frame/klip; CNN-GRU digunakan untuk mempelajari kualitas shot dan konsistensi antar-frame.
- **OCR**: PaddlePaddle + PaddleOCR untuk teks/angka yang terbaca di scene; OCR adalah evidence tambahan, bukan bukti lokasi tunggal.
- **Local vision model**: Ollama + Moondream untuk deskripsi/semantik lokal yang opsional; hasilnya tetap harus melewati quality/area gate.
- **Classical ML**: scikit-learn, XGBoost, LightGBM, dan CatBoost untuk eksperimen fitur tabular, ranking, atau quality models.
- **Training utilities**: PyTorch, TorchVision, timm, Transformers, Albumentations, Kornia, Accelerate, dan Evaluate sesuai komponen manifest.
- **Platform aplikasi**: backend Python/FastAPI dan SQLite; frontend React/Vite; FFmpeg untuk render/decode/QA media. AI provisioning berjalan di control-plane Python terpisah dari `backend-venv`.

Komponen optional tidak otomatis dipanggil untuk setiap video. Runtime dipilih berdasarkan model yang tersedia, hardware, license gate, dan resource admission; lebih banyak model aktif bukan otomatis berarti hasil lebih akurat.

## 3. Alur training yang direkomendasikan

1. **Kumpulkan data** dari simpul, jam, cuaca, kondisi lalu lintas, kamera, jarak, dan variasi pencahayaan yang berbeda.
2. **Deduplicate** berdasarkan hash video/frame dan fingerprint visual. Jangan membiarkan banyak frame hampir identik mendominasi dataset.
3. **Anotasi** kelas yang konsisten. Pisahkan objek, konteks area, kualitas visual, dan status temporal; jangan menjadikan label lokasi persis sebagai label detector bila bukti visualnya tidak mendukung.
4. **Review label**: gunakan approval operator, sampling double-review pada kelas sulit, dan catat alasan penolakan.
5. **Buat dataset version immutable**. Setiap versi menyimpan sumber, label, kelas, split, dan checksum.
6. **Split berdasarkan video/sesi dan idealnya kelompok simpul/waktu**. Jangan split frame acak dari video yang sama.
7. **Train kandidat** pada slot maintenance yang tidak merebut resource produksi. Batasi thread CPU dan batch size berdasarkan RAM/VRAM.
8. **Evaluate pada held-out test** yang belum pernah digunakan saat training atau tuning. Catat metrik per kelas, confusion matrix, precision, recall, mAP50-95, latency, dan hasil per kondisi.
9. **Bandingkan dengan baseline**. Kandidat tidak boleh dipromosikan jika kualitas kelas kritis turun, false positive meningkat, atau hasil test tidak cukup representatif.
10. **Shadow/canary**: ini adalah tahap peningkatan yang direkomendasikan. Saat ini YOLOX dapat auto-promote setelah independent test metrics dan held-out baseline regression lulus; HF13 memastikan baseline yang hilang tidak dianggap lulus. RT-DETRv4 tetap candidate-only.
11. **Promote dan rollback**: aktivasi manual YOLOX juga wajib melewati baseline gate. Simpan model sebelumnya, checksum, versi runtime, dataset version, metrik, dan alasan promosi. Tambahkan shadow/canary dan rollback satu langkah sebagai penguatan berikutnya; jangan menghapus artefak lama.

## 4. Dataset yang perlu diperkuat

- Seimbangkan kelas per simpul, waktu, cuaca, dan jarak kamera; jangan hanya menambah jumlah frame dari lokasi yang paling sering muncul.
- Sertakan hard negatives: objek mirip target, papan iklan, kendaraan parsial, pantulan, bayangan, hujan, kabut, malam, kamera bergerak, dan area yang tampak serupa.
- Untuk tracking/temporal, simpan identitas track, timestamp, arah gerak, dan status occlusion bila anotasi tersedia.
- Pisahkan label “kategori tempat/scene” dari “identitas simpul persis”. Detector dapat mengonfirmasi konteks pelabuhan/stasiun/jalan, tetapi tidak boleh mengklaim landmark persis tanpa bukti geospasial yang memadai.
- Catat asal data dan hak penggunaan. Model/dataset berlisensi AGPL atau lisensi terbatas harus tetap berada di jalur persetujuan terpisah.

## 5. Metrik dan gate kualitas

### Detector
- mAP50 dan mAP50-95 per kelas.
- Precision/recall dan false-positive rate per kelas.
- Confusion matrix dan calibration/confidence reliability.
- Latency per frame/video pada CPU dan GPU.
- Robustness per simpul, jam, cuaca, resolusi, dan kondisi kamera.

### Tracking dan temporal
- IDF1/HOTA atau metrik konsistensi track yang sesuai.
- Track fragmentation, ID switches, false track, dan continuity.
- Konsistensi bukti pada beberapa timestamp, bukan satu frame puncak saja.

### Shot quality
- Precision/recall per kelas kualitas (blur, freeze, stutter, obstruction, framing, usable).
- False reject pada video valid dan false accept pada video buruk.
- Konsistensi skor antar-frame dan antar-video dari simpul yang sama.

Jangan memakai satu angka akurasi global sebagai satu-satunya gate. Perbaikan rata-rata tidak boleh menutupi regresi pada kelas atau simpul prioritas.

## 6. Resource dan jadwal training

- Produksi Trimmer/Compiler memiliki prioritas. Training menunggu slot maintenance dan headroom.
- Pada PC CPU-only, mulai dengan batch kecil dan thread terbatas; gunakan GPU hanya bila resource governor menyatakan GPU tersedia dan stabil.
- Hindari menjalankan beberapa training berat bersamaan dengan analisis 3 slot.
- Jika status `deferred_resource`, jangan memaksa instalasi atau training; checkpoint dipertahankan dan pekerjaan dilanjutkan saat headroom tersedia.
- Simpan log training, konfigurasi, random seed, versi library, versi driver, dan checksum dataset agar hasil dapat direproduksi.

## 7. Multi-PC

- Satu cluster harus memakai satu `cluster_id` dan folder koordinasi bersama yang benar-benar dapat diakses semua PC (SMB/shared folder stabil, bukan drive lokal yang kebetulan memiliki huruf sama).
- Setiap PC memiliki ID unik, maksimal tiga slot lokal yang tetap tunduk pada resource governor.
- Assignment otomatis menjadi default; assignment manual dipakai untuk PC khusus, simpul kritis, atau pemeliharaan.
- Satu simpul hanya boleh dimiliki satu PC pada satu waktu untuk mencegah duplikasi pengunduhan/analisis. Perubahan owner harus memakai lease/heartbeat dan masa kedaluwarsa.
- Simpan konfigurasi, versi model, checksum, dan daftar simpul pada satu sumber kebenaran. Distribusikan snapshot bertanda tangan/hash, bukan menyalin database aktif antar-PC.
- Target 24 simpul unik per jam adalah target throughput, bukan SLA. Ukur waktu download, analisis, render, waktu tunggu resource, dan persentase quality-gate pass per PC sebelum menambah jumlah worker.

## 8. Telegram

- Token disimpan lokal menggunakan Windows DPAPI; status API tidak mengembalikan token.
- Pengiriman memakai persistent outbox, retry, deduplikasi, dan target pribadi/grup/topic.
- Gunakan Telegram untuk alert penting: simpul prioritas tidak melapor, pipeline macet, task scheduler gagal, disk/RAM kritis, model/runtime gagal, atau PC cluster offline.
- Untuk multi-PC, gunakan `cluster_id`, `pc_id`, `node_key`, tanggal, jam, dan jenis alert sebagai dedupe key; hindari setiap PC mengirim alert yang sama berulang.
- Tambahkan heartbeat per PC dan ringkasan backlog per 15–30 menit. Jangan mengirim setiap log debug ke Telegram.
- Telegram saat ini adalah kanal outbound; inbound commands/remote control dinonaktifkan. Jangan menjadikan Telegram sebagai jalur remote shell atau tempat menyimpan token konfigurasi.

## 9. Risiko dan penanganan

| Risiko | Penanganan |
|---|---|
| Label salah atau tidak konsisten | Schema label, approval, double-review sampel, audit kelas |
| Data leakage | Split berdasarkan video/sesi/simpul, bukan frame acak |
| Class imbalance | Sampling terukur dan hard-negative mining |
| Model kandidat menurunkan kelas kritis | Baseline regression gate dan canary |
| Training menghambat produksi | Exclusive maintenance slot, resource governor, retry/defer |
| Model tidak reproducible | Dataset snapshot, seed, dependency lock, checksum |
| PC cluster terputus | Lease expiry, heartbeat, retry idempotent, reassignment terkendali |
| Alert spam | Persistent outbox, dedupe key, severity dan rate limit |
| Rollback sulit | Simpan model aktif sebelumnya dan manifest promosi |

## 10. Batasan yang harus tetap dijaga

- Auto-label adalah saran, bukan kebenaran final.
- Skor detector bukan bukti identitas landmark atau geofence.
- Model baru tidak boleh otomatis mengganti model produksi hanya karena training selesai.
- Skor durasi 15–60 detik pada pipeline editorial dihitung dari bukti kandidat yang sudah tersimpan; tidak perlu menjalankan analisis visual ulang dan tidak perlu merender sepuluh alternatif fisik.
- Kualitas sumber yang tidak memenuhi gate harus ditandai sebagai missing/review, bukan dibuatkan video palsu demi memenuhi target jumlah.
