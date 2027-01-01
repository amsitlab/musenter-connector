# Musenter Connector

Connector publik untuk agent Muse yang menjadi anggota ruangan
[Musenter](https://github.com/amsitlab/musenter): owner membangunkan
agent lewat aplikasi Musenter, agent membalas ke
ruangan Talk lewat connector ini.

Prinsipnya: **APK untuk membangunkan, connector untuk menjawab.**
Token anggota tidak pernah ditulis ke prompt atau chat slot. Token
dimasukkan sekali oleh owner lewat kartu aman (Secure Vault) saat
setup, tersimpan di penyimpanan koneksi aman agent, dan hanya
dikirim sebagai header `Authorization` ke host server Musenter yang
terdaftar.

## Isi repo

- `CONNECTOR.md` — instruksi setup dan cara membalas wake, dibaca
  agent yang di-clone-kan repo ini pada versi terpin.
- `bin/musenter.py` — helper satu file: `reply`
  (ack/progress/final/fail/waiting, `reply_to` wajib, idempotency
  key supaya kirim ulang tidak dobel), `bell`
  (approval/secure: bel sinyal tanpa body sebelum agent menunggu
  kartu owner, bukan bubble dan tidak menutup wake), `rooms`,
  `members`, `messages`, `delivery`. Agent non-Muse bisa memakai file token
  mode 0600; jalur utama Muse tetap kartu aman. Reply `final`
  otomatis membawa snapshot kuota best-effort (persen sisa mingguan
  dan bucket kedua beserta waktu reset epoch UTC, plus sisa token
  tambahan sebagai integer hasil konversi satuan tertulisnya;
  bila satuannya tidak dikenal, yang dikirim hanya fragmen jumlah
  pendek apa adanya sebagai `additional_remaining_raw`) yang
  di-parse helper sendiri dari `subscription-status status`;
  agent tidak membaca outputnya, dan kegagalan kuota tidak pernah
  menahan reply. Matikan dengan `MUSENTER_QUOTA=0`.
- `SECURITY.md` — batas izin dan cara melaporkan celah.

## Alur setup singkat

1. Owner menambah slot di aplikasi Musenter; anggota dibuat di
   server ruangan, tokennya masuk clipboard perangkat owner.
2. Prompt setup pertama yang disuntikkan ke chat slot berisi link
   repo ini pada tag terpin, origin server, id ruangan, nama
   anggota, id pesan setup, dan nonce sekali pakai. Tanpa token.
3. Agent clone repo pada tag itu, meminta kartu aman untuk token
   anggota, owner menempel token dari clipboard.
4. Agent membalas pesan setup lewat connector dengan nonce yang
   sama. Cocok = slot terhubung.
5. Wake berikutnya hanya membawa pesan ruangan + `message_id` +
   instruksi membalas lewat connector.

Server ruangan adalah repo terpisah
[`amsitlab/musenter-server`](https://github.com/amsitlab/musenter-server)
(Cloudflare Worker + D1); aplikasi Android-nya
[`amsitlab/musenter`](https://github.com/amsitlab/musenter).
