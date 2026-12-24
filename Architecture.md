# Sistem Mimarisi

## 1. Amaç

Bankaların yayımladığı kredi portföylerini düzenli olarak çeken, doğrulayan, normalize eden ve analiz için veri ambarında saklayan çok kiracılı bir adaptör. Üç kural bütün tasarımı belirler:

1. Bir tenant başka bir tenant'ın verisini göremez.
2. Her `(tenant_id, loan_type)` için yalnız en güncel veri durur.
3. Geçersiz veri gelirse eski veri korunur.

## 2. Bileşenler

```mermaid
flowchart LR
    U[Tarayıcı / API istemcisi] --> W[web :8000<br/>Django + DRF]
    B[bank :8001<br/>simüle banka] -- manifest + CSV --> K[worker]
    K -- alt süreç --> R[loan-normalizer<br/>Rust CLI]
    K -- COPY + transaction --> D[(PostgreSQL 16<br/>dw_* ve ctl_*)]
    W --> D
    W -- CSV yükleme --> B
    K -. opsiyonel: yalnız kategori değeri .-> L[yerel LLM]
```

| Bileşen | Sorumluluk | Kod |
|---|---|---|
| `bank` | CSV çiftini değişmez, numaralı bir sürüm olarak yayımlar. Finansal doğrulama yapmaz | `external_bank/` |
| `worker` | Yeni sürümü fark eder, indirir, normalize ettirir, yayımlar | `adapter/` |
| `loan-normalizer` | CSV'yi akış hâlinde okur, normalize eder, satır kurallarını uygular | `adapter/rust/` |
| `web` | Kimlik doğrulama, tenant izolasyonu, REST API, web arayüzü | `api/`, `dashboard/` |
| `db` | Fact tabloları (`dw_*`) ve kontrol tabloları (`ctl_*`) | `adapter/migrations/` |

Banka ayrı bir süreçtir ve veritabanına erişmez; adaptör ona yalnız HTTP ile ulaşır.

## 3. Bir sync'in yolu

1. Manifest okunur. Sürüm yeni değilse iş `UNCHANGED` olur, dosya indirilmez.
2. Kredi ve ödeme dosyaları **aynı sürümle** indirilir; boyut ve SHA-256 doğrulanır.
3. Rust programı iki dosyayı normalize eder. Çıkış kodu 0: devam, 2: veri hatalı, 3: program arızası.
4. Tek transaction içinde: geçici tablolara `COPY`, SQL çapraz kontrolleri, profil hesabı, durum satırını kilitleme ve sürüm kontrolü, eski dilimi silme, yenisini ekleme.
5. `COMMIT` sonrasında okuyanlar yeni sürümü görür.

| Sonuç | Anlamı | Yeniden deneme |
|---|---|---|
| `SUCCEEDED` | Yeni sürüm yayında | — |
| `REJECTED` | Veri hatalı, eski veri korunur | Otomatik denenmez |
| `FAILED` | Banka, süreç veya veritabanı arızası, eski veri korunur | Artan beklemeyle denenir |
| `UNCHANGED` | Sürüm yayındakinden yeni değil | — |

## 4. Veri ambarı

- `dw_fact_loan`: bir satır, bir kredi. Anahtar `(tenant_id, loan_type, loan_account_number)`.
- `dw_fact_installment`: bir satır, bir taksit. Anahtara `installment_number` eklenir; krediye bileşik yabancı anahtarla bağlanır.
- `dw_field_profile`: alan başına istatistikler, veriyle aynı transaction'da değişir.
- Para `NUMERIC(20,2)`, oran `NUMERIC(14,10)`. Float kullanılmaz.

## 5. Atomik değiştirme

`DELETE` ve `INSERT` aynı transaction'dadır. PostgreSQL'in MVCC modeli sayesinde okuyan kişi `COMMIT` anına kadar eski veriyi tam, sonra yeniyi tam görür. Herhangi bir adımda hata olursa her şey geri alınır.

- **Satır kilidi ve sürüm kontrolü birlikte gerekir.** Kilit aynı anda yazmayı engeller ama sırayı garanti etmez; geç biten eski bir iş yeni sürümü ezmemelidir.
- **`TRUNCATE` kullanılmaz.** Diğer tenant'ları da siler ve okuyanları bloklar.
- **Ret raporu ayrı transaction'da yazılır.** Aynı transaction'da olsaydı rollback raporu da silerdi.

## 6. Tenant izolasyonu

1. Tenant yalnız kimlikten (API anahtarı veya oturum) alınır; istekteki `tenant_id` yalnız karşılaştırılır.
2. Tenant tablolarına filtresiz ORM sorgusu hata fırlatır (`TenantScopedManager`).
3. Veri ambarı tablolarında birincil ve yabancı anahtarlar `tenant_id` içerir.
4. Uygulama, tablo sahibi olmayan sınırlı bir rolle (`app_rw`) bağlanır; tablo oluşturamaz veya silemez. Docker'da `web`, `worker` ve `bank` tablo sahibinin parolasını almaz.
5. Banka tarafında da tenant başına ayrı anahtar vardır.

## 7. Doğrulama ve normalizasyon

Alan türleri, oran birimleri, kategori sözlükleri ve kural seviyeleri tek dosyadadır: `adapter/contracts/fields.toml`.

Oranın birimi sütuna göre bellidir; değerin büyüklüğünden tahmin edilmez:

| Gelen değer | Yüzde sütunu (faiz, KKDF, BSMV) | Kesir sütunu (temerrüt olasılığı) |
|---|---|---|
| `18.5%` veya `1850 bps` | 0.185 | 0.185 |
| `18.5` | 0.185 | reddedilir (1'den büyük olasılık) |
| `0.185` | 0.00185 ve uyarı | 0.185 |

Verilen dosyalarda yüzde sütunlarında 0 ile 1 arasında değer yoktur. `0.9`, %0,9 da olabilir %90 da; bu yüzden değer sütunun birimiyle okunur ve `N013` uyarısıyla işaretlenir.

Kural seviyeleri:

- **FIX:** Yalnız yazım değişir, sayılır.
- **WARNING:** Veri kabul edilir, raporlanır.
- **ERROR:** Bütün snapshot reddedilir. Yalnız yapı, tip, aralık, zorunluluk, tekillik ve referans bütünlüğü için kullanılır.

Verilen örnek dosyalarda aritmetik tutarsızlıklar yaygın olduğu için bunlar WARNING'dir.

**LLM ile kategori eşleme (opsiyonel, varsayılan kapalı).** Rust, tanımadığı kategori değerlerini raporlar. Worker (`adapter/llm_mapper.py`) her değeri önce `ctl_llm_mapping` tablosunda arar, yoksa modele sorar. Kabul edilen cevaplar Rust'a ek sözlük olarak verilir ve dosya yeniden işlenir; sözlüğümüz her zaman önceliklidir. Cache banka başınadır: bir bankanın dosyası başka bir bankanın eşlemesini belirleyemez. Model, istem veya sözlük değişirse eski cevaplar kullanılmaz. Gönderilen veri ve önlemler: [README](README.md#llm-destekli-kategori-eşleme-opsiyonel).

## 8. Büyük dosyalar

Yükleme, indirme, Rust ve `COPY` katmanları akış hâlinde çalışır; dosya belleğe bütün olarak alınmaz. Dosya sınırı 256 MiB'dir.

200 MiB'lık ödeme dosyası (2,36 milyon taksit) bir Apple M2'de boş ambara 108 saniyede, eski sürümün yerine 130 saniyede yüklendi. Dosya 20 MiB'dan 200 MiB'a çıkarken worker belleği 71'den 73 MiB'a çıktı. Ölçüm koşulları ve ayrıntılar: [docs/performance.md](docs/performance.md).

## 9. Teknik kararlar

| Karar | Neden | Değerlendirilen alternatif |
|---|---|---|
| Rust ayrı bir CLI | Çökerse worker ayakta kalır, zaman aşımında durdurulabilir, tek başına test edilir | PyO3 ile Python modülü |
| İş kuyruğu PostgreSQL tablosu | Altı veri kümesi için ek servis gerekmez | Celery + Redis |
| Paylaşılan şema + `tenant_id` | Tek migration, basit işletim | Tenant başına şema veya veritabanı |
| Arayüz sayfaları veriyi API view'larından alır | Tenant filtresi ve parametre kontrolü tek yerde durur | Ayrı ORM sorguları |
| Grafikler sunucuda üretilen SVG, tek küçük JS dosyası | Dış kütüphane ve derleme adımı gerekmez | Chart.js + HTMX |
| LLM yerel çalışır (Qwen3 4B), adresi ayarlanabilir | Kategori değeri bilgisayardan çıkmaz, anahtar gerekmez | Bulut servisi: daha büyük model, ama veri dışarı gider |
| Profil SQL ile hesaplanır | Kesin ondalık sonuç, sabit bellek | pandas |

## 10. Bilinen sınırlar

- Veritabanı başına tek worker çalışır; ikincisi kilidi alamaz ve hata koduyla kapanır. İşler sırayla yapıldığı için çok yavaş inen bir dosya diğer bankaları geciktirir. İndirme süresi sınırlıdır (200 MiB için yaklaşık 28 dakika).
- Büyük bir yayın sürerken diğer bankaların işleri bekler: 200 MiB için yaklaşık iki dakika.
- Cevabın HTTP başlıklarını bayt bayt gönderen bozuk bir banka süre sınırına takılmaz ve worker'ı bekletir. Veri etkilenmez.
- Oturum çerezi `Secure` işaretli değildir, çünkü yerel kurulum HTTP kullanır. HTTPS arkasında `SESSION_COOKIE_SECURE` ve `CSRF_COOKIE_SECURE` açılmalıdır.
- Tenant ayrımı uygulama katmanında ve anahtarlardadır; PostgreSQL satır düzeyi güvenliği (RLS) kullanılmaz. Eklemek için bütün tablolarda `tenant_id` hazırdır.
- LLM, listedeki yanlış bir kodu seçebilir; örneğin `ÖDNMŞ` değerini "ödenmemiş" sanır. Bunu yakalayan otomatik bir kontrol yoktur; eşleme `N014` uyarısı ve kayıt tablosuyla görünür kılınır, insan onayı istenmez.
- Bir iş LLM'e yaklaşık 60 saniyeden uzun süre soru sormaz; bu sürede diğer bankaların işleri bekler. Süre sorular arasında denetlenir, cevabını bayt bayt gönderen bir servis bunu uzatabilir.
- Yalnız CR ile satır sonlandıran dosyalar reddedilir.
- Eski sürümler ambarda tutulmaz; banka son üç sürümü saklar.
