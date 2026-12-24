# Büyük dosya ölçümleri

**Sonuç:** 200 MiB'lık bir ödeme dosyası (2,36 milyon taksit, 236 bin kredi) bankadan veri ambarına boş ambarda 108 saniyede, eski sürümün yerine 130 saniyede yüklendi. Yoğun bir makinedeki ayrı bir koşuda ikinci süre 190 saniyeye çıktı. Worker bu ölçümlerde en fazla 73 MiB, Rust programı 5 MiB bellek kullandı. 20 MiB'lık dosyada bu değerler 71 ve 5 MiB'dı: bellek dosya boyutuyla büyümüyor.

## Ortam

| | |
|---|---|
| Tarih | 23 Aralık 2026 |
| Makine | Apple M2, 8 çekirdek, 16 GB RAM, SSD, macOS 26.7.3 |
| Yazılım | PostgreSQL 16.16 (varsayılan ayarlar, `shared_buffers` 128 MB, `work_mem` 4 MB), Python 3.12.16, Rust 1.100.1 |
| Veri | `scripts/generate_large_dataset.py`, RETAIL, sentetik, 0 ERROR |

Ölçüm sırasında bilgisayarda başka işler de çalışıyordu; süreler kabaca okunmalıdır. Her boyut bir kez ölçüldü. Docker içinde ve Linux'ta ölçüm yapılmadı.

## Süre

Saniye. v1 boş ambara yüklenir, v2 aynı boyuttadır ve v1'in yerine geçer.

| Adım | 20 MiB v1 | 20 MiB v2 | 100 MiB v1 | 100 MiB v2 | 200 MiB v1 | 200 MiB v2 |
|---|---:|---:|---:|---:|---:|---:|
| Bankaya yükleme (HTTP) | 0,2 | 0,1 | 0,5 | 0,5 | 1,0 | 1,0 |
| **Sync, toplam** | **9,2** | **12,6** | **60,7** | **62,5** | **108,2** | **129,6** |
| – Bankadan indirme | 0,0 | 0,0 | 0,2 | 0,2 | 0,3 | 0,5 |
| – Rust: iki dosya | 0,6 | 0,7 | 2,7 | 3,5 | 5,2 | 5,4 |
| – Yayın transaction'ı | 8,1 | 11,3 | 57,4 | 58,3 | 102,3 | 123,0 |

Yayın transaction'ının içi (0,1 saniyede bir örneklenen tahmin, saniye):

| Parça | 20 MiB v2 | 100 MiB v2 | 200 MiB v2 |
|---|---:|---:|---:|
| `COPY` + `ANALYZE` | 1,3 | 3,6 | 4,8 |
| SQL çapraz kontrolleri | 2,2 | 9,1 | 23,4 |
| Profil hesabı | 1,3 | 7,9 | 19,2 |
| Eski satırları silme | 0,7 | 5,0 | 12,4 |
| Yeni satırları ekleme | 5,3 | 31,7 | 60,9 |

En uzun tek sorgu taksit `INSERT`'idir (200 MiB'da 58 saniye); süresi yabancı anahtar kontrolünü ve birincil anahtar indeksini de içerir. Süre sınırları uzaktadır: sorgu başına 15 dakika, Rust için dosya başına 10 dakika.

## Bellek

Sürecin en yüksek RSS değeri, MiB.

| Süreç | 20 MiB | 100 MiB | 200 MiB |
|---|---:|---:|---:|
| Worker (Python) | 71 | 72 | 73 |
| `loan-normalizer` (Rust) | 5 | 5 | 5 |
| Banka (gunicorn süreci) | 48 | 47 | 45 |
| API (gunicorn süreci) | 51 | 51 | 40 |
| PostgreSQL bağlantısı | 155 | 198 | 179 |

PostgreSQL satırı, bütün bağlantıların paylaştığı 128 MB'lık `shared_buffers` alanını da içerir.

## Disk

MiB. Geçici dosyalar iş bitince silinir.

| | 20 MiB | 100 MiB | 200 MiB |
|---|---:|---:|---:|
| Geçici klasör, en yüksek (ham + normalize edilmiş dosyalar) | 51 | 259 | 519 |
| Banka deposu, iki sürüm | 47 | 235 | 471 |
| Veritabanı, v1 sonrası | 60 | 272 | 532 |
| Veritabanı, v2 sonrası | 113 | 533 | 1053 |
| v2 yayınının WAL kaydı (bütün sunucu) | 87 | 470 | 1409 |

`DELETE` eski satırları hemen diskten silmez; bu yüzden veritabanı v2'den sonra iki kat görünür. Alanı autovacuum yeniden kullanılabilir yapar. PostgreSQL'in kendi geçici tabloları bu tabloda yoktur.

## 200 MiB yüklüyken API

Üç isteğin ortancası, milisaniye: kredilerin ilk sayfası 60, taksitlerin ilk sayfası 423, tek kredinin taksitleri 7, taksitlerin son sayfası 1350, profil 7. Taksit sayfalarında süreyi toplam sayının hesaplanması ve `OFFSET` belirler; son sayfa bu yüzden en yavaş olandır.

## Farklı içerikle büyük dosyalar

Aynı zincir, birer kez. İlk iki satırda bilgisayarda aynı anda testler de çalışıyordu. Sentetik dosyalarda (1., 3. ve 4. satır) kredi numaraları sıralıydı; bu, PostgreSQL için yukarıdaki ölçümlerden daha kolaydır.

| Dosya | Sonuç | Sync | Worker tepe bellek |
|---|---|---:|---:|
| Karışık yazımlı ama geçerli (`make_variants.py --mode messy`), 199 MiB | `SUCCEEDED` | 67 sn | 74 MiB |
| Verilen RETAIL dosyalarının 10 kopyası, kredi numaraları değiştirilmiş, 219 MiB | `SUCCEEDED` | 163 sn | 72 MiB |
| Bütün ödemeler yetim, 200 MiB | `REJECTED` | 15 sn | 72 MiB |
| Bütün satırlar aynı kredi numarasıyla (yaklaşık 180 MiB) | `REJECTED` | 16 sn | 72 MiB |

## Uzun yaşayan tek bağlantı

Yukarıdaki her sync yeni bir worker süreciyle yapıldı. Gerçek worker ise tek bir veritabanı bağlantısını uzun süre kullanır ve PostgreSQL sorgu planlarını bağlantı içinde saklar. Bu yüzden aynı bağlantıda art arda dokuz yayın denendi: çok küçük (yaklaşık 35 taksit) ve 50 MiB'lık dosyalar, sıralı ve karışık kredi numaraları, dolu ambar, ikinci bir tenant ve güncellenmemiş istatistikler. 50 MiB'lık altı yayın 20-41 saniye sürdü; incelenen planların hiçbirinde iç içe döngü (`Nested Loop`) yoktu.

## Bilinen sınırlar

- Dosya sınırı 256 MiB'dir; 219 MiB'dan büyük dosya denenmedi.
- Banka gunicorn ile 300 saniye zaman aşımıyla çalışır. 200 MiB'lık bir yükleme bu süreye sığmak için saniyede en az 0,8 MiB hız ister (hesap, ölçüm değil).
- Tek worker olduğu için büyük bir yayın sürerken diğer bankaların işleri sırada bekler.

## Yeniden ölçmek

```bash
make bench        # 20, 100 ve 200 MiB; kendi veritabanını oluşturur ve siler
make test-slow    # 200 MiB'lık dosyayı iki kez yükleyen test
```

Dizüstü bilgisayarda kapağı açık tutun ve uykuyu kapatın: uyku sırasında iş durur, geçen süre yanlış görünür. Yerel PostgreSQL ve yaklaşık 4 GB boş disk gerekir. Ölçüm betiği `scripts/bench.py`, süreçleri dışarıdan izler; ürün kodunda ölçüm kodu yoktur.
